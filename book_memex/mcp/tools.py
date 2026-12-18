"""MCP tool implementations for book-memex.

Each ``*_impl`` function takes the SQLAlchemy session (plus plain arguments)
and returns a JSON-ready dict; ``mcp/server.py`` registers them as tools.
The contract-v2 surface (memex ``docs/contract.md``, C12-C23):

- records: ``get_record_impl`` (C13 not-found, C15 fragment echo and
  resolution), ``get_record_kinds_impl`` (C11 plus ``updated_column``);
- lifecycle: ``archive_record_impl`` / ``restore_record_impl`` (C18) for
  books, notes and reading sessions;
- notes: ``add_marginalia_impl``, ``list_marginalia_impl``,
  ``update_marginalia_impl`` (C18 names: ``target_uris``, ``body``);
- reading: ``search_books_impl``, ``search_content_impl``,
  ``get_segments_impl``, ``recent_activity_impl``, ``library_stats_impl``;
  every list is bounded (C23: clamped ``limit``, ``offset``, ``has_more``,
  ``next_offset``).

The older single-purpose functions (``get_marginalia_impl``,
``delete_marginalia_impl``, ``search_book_content_impl``,
``get_segment_impl`` and the rest) back the deprecated alias tools and keep
their old result shapes for one release.
"""
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy import DateTime, inspect as sa_inspect, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from arkiv.kit.uri import not_found

from book_memex.core.fts import fts_query, safe_fts_query
from book_memex.core.uri import InvalidUriError, build_uri, parse_uri
from book_memex.db.models import (
    Book, Author, Subject, Tag, PersonalMetadata, Marginalia,
    ReadingSession, BookContent, File, marginalia_books, utc_stamp,
)
from book_memex.mcp.sql_executor import ReadOnlySQLExecutor
from book_memex.services.content_search import (
    content_fragment, make_snippet, search_content,
)
from book_memex.services.marginalia_service import MarginaliaService
from book_memex.services.reading_session_service import ReadingSessionService

# C23 list bounds: (default, maximum) per tool. Values outside 1..maximum clamp.
LIST_LIMITS = {
    "list_marginalia": (50, 200),
    "list_reading_sessions": (50, 200),
    "search_books": (20, 100),
    "search_content": (20, 100),
    "get_segments": (10, 50),
    "recent_activity": (50, 200),
    "list_changes": (500, 5000),
}
#: get_segments: characters of segment text per call (default, minimum, maximum).
SEGMENT_TEXT_BUDGET = (60_000, 1_000, 200_000)
#: Characters of a book description in get_record.
DESCRIPTION_CHARS = 4_000

HARD_DELETE_ENV = "BOOK_MEMEX_MCP_HARD_DELETE"


def _ts(value: Optional[datetime]) -> Optional[str]:
    """A stored (naive UTC) time in the contract's C17 form, or None."""
    return utc_stamp(value) if value is not None else None


def _clamp_limit(value: Any, tool: str) -> int:
    default, maximum = LIST_LIMITS[tool]
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("limit must be an integer")
    return max(1, min(value, maximum))


def _clamp_offset(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("offset must be an integer")
    return max(0, value)


def _page(key: str, rows: List[Any], limit: int, offset: int) -> Dict[str, Any]:
    """C23 envelope from up to ``limit + 1`` fetched rows."""
    has_more = len(rows) > limit
    out: Dict[str, Any] = {key: rows[:limit], "has_more": has_more}
    if has_more:
        out["next_offset"] = offset + limit
    return out


def _resolve_book_ref(
    session: Session,
    book_uri: Optional[str] = None,
    book_id: Optional[int] = None,
    *,
    required: bool = True,
) -> Tuple[Optional[Book], Optional[Dict[str, str]]]:
    """``(book, None)``, or ``(None, not_found_payload)`` for a URI that names
    no book. A malformed or non-book URI raises ValueError; an unknown
    integer ``book_id`` (the deprecated form) raises LookupError. Archived
    books resolve (callers filter them when they must)."""
    if book_uri is not None and book_id is not None:
        raise ValueError("pass book_uri or book_id, not both")
    if book_uri is not None:
        try:
            parsed = parse_uri(book_uri)
        except InvalidUriError as exc:
            raise ValueError(f"invalid book URI: {exc}") from None
        if parsed.kind != "book":
            raise ValueError(f"expected a book-memex://book/<id> URI, got kind {parsed.kind!r}")
        book = _lookup(session, "book", parsed.id)
        if book is None:
            return None, not_found(book_uri)
        return book, None
    if book_id is not None:
        if isinstance(book_id, bool) or not isinstance(book_id, int):
            raise ValueError("book_id must be an integer")
        book = session.get(Book, book_id)
        if book is None:
            raise LookupError(f"Book {book_id} not found")
        return book, None
    if required:
        raise ValueError("book_uri is required")
    return None, None


def get_schema_impl(session: Session) -> Dict[str, Any]:
    """The library schema for agents (contract C14): tables and views with
    DDL, typed columns and their semantics, FTS5 tables, and query tips.
    FTS5 shadow tables and legacy tables are hidden."""
    from book_memex.mcp.schema import get_schema

    return get_schema(session)


def execute_sql_impl(
    db_path: Path,
    sql: str,
    params: Optional[List[Any]] = None,
    max_rows: int = 1000,
) -> Dict[str, Any]:
    """Read-only SQL in the older result shape (rows as lists).

    ``{columns, rows: [[...]], row_count}`` plus ``truncated: True`` when the
    row cap cut the result, or ``{"error": message}``. The MCP
    ``execute_sql`` tool uses :func:`book_memex.mcp.sql_executor.run_sql`
    (the C12 envelope) instead.
    """
    executor = ReadOnlySQLExecutor(db_path)
    return executor.execute(sql, params=params, max_rows=max_rows)


# ---------------------------------------------------------------------------
# update_books_impl helpers
# ---------------------------------------------------------------------------

#: Columns update_books refuses, with the reason. The lifecycle has one
#: path (contract C18): archive_record keeps the first archive time, which
#: a plain column write overwrote; and changed_at is the C16 cursor that
#: the archive stamps on every write (a value given here was overwritten).
_SYSTEM_FIELDS = {
    "archived_at": "archived_at is not editable here; use archive_record or restore_record",
    "changed_at": "changed_at is the change cursor; the archive sets it on every write",
}


def _get_book_columns() -> Set[str]:
    """Get updatable column names from Book model."""
    mapper = sa_inspect(Book)
    skip = {"id", "unique_id", "created_at", "updated_at", *_SYSTEM_FIELDS}
    return {c.key for c in mapper.column_attrs if c.key not in skip}


def _get_personal_columns() -> Set[str]:
    """Get updatable column names from PersonalMetadata model."""
    mapper = sa_inspect(PersonalMetadata)
    skip = {"id", "book_id", *_SYSTEM_FIELDS}
    return {c.key for c in mapper.column_attrs if c.key not in skip}


_COLLECTION_OPS = {"add_tags", "remove_tags", "add_authors", "remove_authors",
                   "add_subjects", "remove_subjects"}
_SPECIAL_OPS = {"merge_into"}


def _coerce_scalar(model, key: str, value: Any) -> Any:
    """Convert a JSON value to what the ORM column expects.

    MCP arguments arrive as JSON, so DateTime columns (archived_at,
    date_started, date_finished, ...) get ISO strings, which SQLite's
    DateTime type rejects at flush. Parse them; aware times are stored as
    naive UTC like every other timestamp in the library. A trailing ``Z``
    (the usual JSON form) is rewritten as ``+00:00`` first, because
    ``fromisoformat`` only accepts it from Python 3.11.
    """
    column = sa_inspect(model).columns.get(key)
    if (
        column is not None
        and isinstance(column.type, DateTime)
        and isinstance(value, str)
    ):
        text = value[:-1] + "+00:00" if value[-1:] in ("Z", "z") else value
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            raise ValueError(f"{key}: expected an ISO 8601 date or datetime, got {value!r}")
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed
    return value


def _apply_book_update(
    session: Session,
    book: Book,
    fields: Dict[str, Any],
    book_cols: Set[str],
    personal_cols: Set[str],
) -> Optional[str]:
    """Apply one book's updates. Returns an error message, or None on success."""
    # Check merge_into exclusivity
    if "merge_into" in fields:
        if len(fields) > 1:
            return "merge_into is mutually exclusive with other fields"
        _merge_book(session, book, fields["merge_into"])
        return None

    # Validate all fields first
    unknown = set(fields.keys()) - book_cols - personal_cols - _COLLECTION_OPS - _SPECIAL_OPS
    if unknown:
        return f"Unknown fields: {', '.join(sorted(unknown))}"

    # Apply scalar Book fields
    for key in set(fields.keys()) & book_cols:
        setattr(book, key, _coerce_scalar(Book, key, fields[key]))

    # Apply PersonalMetadata fields
    pm_fields = set(fields.keys()) & personal_cols
    if pm_fields:
        if not book.personal:
            book.personal = PersonalMetadata(book_id=book.id)
            session.add(book.personal)
        for key in pm_fields:
            setattr(book.personal, key, _coerce_scalar(PersonalMetadata, key, fields[key]))

    # Apply collection operations
    _apply_collection_ops(session, book, fields)

    # Keep books_fts (not trigger-maintained) in sync when a
    # searchable metadata field changed (BM-5).
    if "title" in fields or "description" in fields:
        from ..services.text_extraction import reindex_book_metadata
        reindex_book_metadata(session, book.id)
    return None


def update_books_impl(
    session: Session,
    updates: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """Apply updates to books. Returns {updated: [...], errors: {...}}.

    Keys are book ids (``"12"``) or book URIs (``book-memex://book/<id>``);
    results use the same keys (ids as integers). ``reading_status`` must be
    one of unread, reading, read, abandoned; ``rating`` is 0-5 and
    ``reading_progress`` 0-100.

    Each book's changes run in their own savepoint and are flushed inside
    it, so a book is listed under ``updated`` only once its changes reached
    the database; a constraint or type error lists it under ``errors`` only
    and rolls back just that book (audit 2026-12-17, book-A-B19).
    """
    book_cols = _get_book_columns()
    personal_cols = _get_personal_columns()
    updated = []
    errors = {}

    for book_key, fields in updates.items():
        try:
            book_id = _book_id_from_key(session, book_key)
        except (ValueError, TypeError) as exc:
            errors[book_key] = str(exc)
            continue
        if book_id is None:
            errors[book_key] = f"Book {book_key} not found"
            continue
        # Results are keyed as the caller keyed them (an id or a URI).
        book_key_out = book_id if not _is_uri(book_key) else book_key
        if not isinstance(fields, dict):
            errors[book_key_out] = "the update for a book must be an object of fields"
            continue

        error: Optional[str] = None
        try:
            error = _validate_fields(fields)
            if error is not None:
                errors[book_key_out] = error
                continue
            with session.begin_nested():
                book = session.get(Book, book_id)
                if not book:
                    error = f"Book {book_id} not found"
                else:
                    error = _apply_book_update(
                        session, book, fields, book_cols, personal_cols
                    )
                    if error is None:
                        session.flush()
        except Exception as e:
            errors[book_key_out] = str(e)
            continue
        if error is None:
            updated.append(book_key_out)
        else:
            errors[book_key_out] = error

    session.commit()
    return {"updated": updated, "errors": errors}


def _is_uri(key: Any) -> bool:
    return isinstance(key, str) and "://" in key


def _book_id_from_key(session: Session, key: Any) -> Optional[int]:
    """An update key is a book id (``"12"``) or a book URI. Returns the
    integer id, or None for a URI that names no book."""
    if _is_uri(key):
        book, missing = _resolve_book_ref(session, book_uri=key)
        return None if missing else book.id
    try:
        return int(key)
    except (ValueError, TypeError):
        raise ValueError(f"Invalid book ID: {key!r}") from None


_READING_STATUSES = ("unread", "reading", "read", "abandoned")
# field -> (minimum, maximum) for numeric personal fields.
_RANGES = {"rating": (0, 5), "reading_progress": (0, 100)}


def _validate_fields(fields: Dict[str, Any]) -> Optional[str]:
    """Enum and range checks for personal fields (audit book-A-B19), and
    the system columns update_books refuses (:data:`_SYSTEM_FIELDS`)."""
    for name, reason in _SYSTEM_FIELDS.items():
        if name in fields:
            return reason
    status = fields.get("reading_status")
    if "reading_status" in fields and status is not None and status not in _READING_STATUSES:
        return f"reading_status must be one of {', '.join(_READING_STATUSES)}, got {status!r}"
    for name, (low, high) in _RANGES.items():
        if name in fields and fields[name] is not None:
            value = fields[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return f"{name} must be a number from {low} to {high}, got {value!r}"
            if not low <= value <= high:
                return f"{name} must be from {low} to {high}, got {value!r}"
    return None


def _merge_book(session: Session, source: Book, target_ref: Any):
    """Merge *source* into the target (an integer id or a book URI) through
    the shared merge service (``services.book_merge.merge_book_into``), the
    same code ``Library.merge_books`` runs. The source's URI keeps resolving
    through ``book_aliases`` (``get_record`` returns ``merged_into``). No
    commit here; the caller (update_books_impl) owns the transaction.
    """
    from book_memex.services.book_merge import merge_book_into

    if isinstance(target_ref, str) and not target_ref.lstrip("-").isdigit():
        target, missing = _resolve_book_ref(session, target_ref, None)
        if missing:
            raise ValueError(f"Target book {target_ref} not found")
    else:
        try:
            target_id = int(target_ref)
        except (TypeError, ValueError):
            raise ValueError("merge_into must be a book id or a book URI") from None
        if target_id == source.id:
            raise ValueError("cannot merge a book into itself")
        target = session.get(Book, target_id)
        if not target:
            raise ValueError(f"Target book {target_id} not found")
    merge_book_into(session, source, target)


def _apply_collection_ops(session: Session, book: Book, fields: Dict[str, Any]):
    """Apply add_/remove_ collection operations."""
    if "add_tags" in fields:
        for tag_path in fields["add_tags"]:
            _ensure_tag(session, book, tag_path)
    if "remove_tags" in fields:
        remove_paths = set(fields["remove_tags"])
        book.tags = [t for t in book.tags if t.path not in remove_paths]
    if "add_authors" in fields:
        for name in fields["add_authors"]:
            author = session.query(Author).filter_by(name=name).first()
            if not author:
                author = Author(name=name, sort_name=name)
                session.add(author)
            if author not in book.authors:
                book.authors.append(author)
    if "remove_authors" in fields:
        remove_names = set(fields["remove_authors"])
        book.authors = [a for a in book.authors if a.name not in remove_names]
    if "add_subjects" in fields:
        for name in fields["add_subjects"]:
            subject = session.query(Subject).filter_by(name=name).first()
            if not subject:
                subject = Subject(name=name)
                session.add(subject)
            if subject not in book.subjects:
                book.subjects.append(subject)
    if "remove_subjects" in fields:
        remove_names = set(fields["remove_subjects"])
        book.subjects = [s for s in book.subjects if s.name not in remove_names]


def _ensure_tag(session: Session, book: Book, tag_path: str):
    """Create tag hierarchy if needed and add to book."""
    tag = session.query(Tag).filter_by(path=tag_path).first()
    if not tag:
        parts = tag_path.split("/")
        parent = None
        for i, part in enumerate(parts):
            partial_path = "/".join(parts[:i + 1])
            existing = session.query(Tag).filter_by(path=partial_path).first()
            if existing:
                parent = existing
            else:
                new_tag = Tag(name=part, path=partial_path, parent_id=parent.id if parent else None)
                session.add(new_tag)
                session.flush()
                parent = new_tag
        tag = parent
    if tag and tag not in book.tags:
        book.tags.append(tag)


# ---------------------------------------------------------------------------
# Serializers
# ---------------------------------------------------------------------------


def _marginalia_to_dict(m: Marginalia) -> Dict[str, Any]:
    """A note as get_record returns it (contract C18 fields plus the older
    names ``uuid``, ``content`` and ``book_uris``, kept for one release).

    ``target_uris`` also names linked books that were hard-deleted since
    (``orphan_book_uris``, audit book-A-B15), so a note keeps saying what it
    was about; ``book_uris`` and ``book_ids`` list live links only."""
    book_uris = [b.uri for b in m.books]
    return {
        "uri": m.uri,
        "kind": "marginalia",
        "id": m.uuid,
        "uuid": m.uuid,
        "body": m.content,
        "content": m.content,
        "highlighted_text": m.highlighted_text,
        "target_uris": m.target_uris,
        "book_uris": book_uris,
        "book_ids": [b.id for b in m.books],
        "page_number": m.page_number,
        "position": m.position,
        "category": m.category,
        "color": m.color,
        "pinned": bool(m.pinned),
        "scope": m.scope,
        "created_at": _ts(m.created_at),
        "updated_at": _ts(m.updated_at or m.created_at),
        "archived_at": _ts(m.archived_at),
    }


def _reading_session_to_dict(rs: ReadingSession) -> Dict[str, Any]:
    """A reading session as get_record returns it."""
    return {
        "uri": rs.uri,
        "kind": "reading",
        "id": rs.uuid,
        "uuid": rs.uuid,
        "book_id": rs.book_id,
        "book_uri": rs.book.uri if rs.book is not None else None,
        "start_time": _ts(rs.start_time),
        "end_time": _ts(rs.end_time),
        "start_anchor": rs.start_anchor,
        "end_anchor": rs.end_anchor,
        "pages_read": rs.pages_read,
        "updated_at": _ts(rs.updated_at or rs.end_time or rs.start_time),
        "archived_at": _ts(rs.archived_at),
    }


def _live_formats(book: Book) -> List[str]:
    return sorted({(f.format or "").lower() for f in book.files if f.archived_at is None})


def _book_to_dict(book: Book) -> Dict[str, Any]:
    """A book as get_record returns it. The description is bounded."""
    description = book.description
    truncated = description is not None and len(description) > DESCRIPTION_CHARS
    record = {
        "uri": book.uri,
        "kind": "book",
        "id": book.id,
        "unique_id": book.unique_id,
        "title": book.title,
        "subtitle": book.subtitle,
        "authors": [a.name for a in book.authors],
        "language": book.language,
        "publisher": book.publisher,
        "publication_date": book.publication_date,
        "series": book.series,
        "series_index": book.series_index,
        "description": description[:DESCRIPTION_CHARS] if truncated else description,
        "identifiers": {i.scheme: i.value for i in book.identifiers},
        "identifier_list": [{"scheme": i.scheme, "value": i.value} for i in book.identifiers],
        "subjects": [s.name for s in book.subjects],
        "formats": _live_formats(book),
        "created_at": _ts(book.created_at),
        "updated_at": _ts(book.updated_at),
        "archived_at": _ts(book.archived_at),
    }
    if truncated:
        record["description_truncated"] = True
    return record


def _book_summary(book: Book) -> Dict[str, Any]:
    """A short book entry for search and list results."""
    pm = book.personal
    return {
        "uri": book.uri,
        "title": book.title,
        "subtitle": book.subtitle,
        "authors": [a.name for a in book.authors],
        "language": book.language,
        "publication_date": book.publication_date,
        "series": book.series,
        "formats": _live_formats(book),
        "reading_status": (pm.reading_status if pm is not None else None) or "unread",
        "favorite": bool(pm.favorite) if pm is not None else False,
        "rating": pm.rating if pm is not None else None,
        "archived_at": _ts(book.archived_at),
    }


# ---------------------------------------------------------------------------
# Records (C11, C13, C15) and lifecycle (C18)
# ---------------------------------------------------------------------------


def _record_key_columns() -> Dict[str, Any]:
    """URI kind -> the ORM column holding that kind's raw id.

    The storage side of core.uri.KINDS (which stays SQLAlchemy-free):
    get_record dispatches on these kinds and get_record_kinds declares them;
    a test pins the keys to KINDS.
    """
    return {
        "book": Book.unique_id,
        "marginalia": Marginalia.uuid,
        "reading": ReadingSession.uuid,
    }


def get_record_kinds_impl(session: Optional[Session] = None) -> Dict[str, Any]:
    """The record kinds get_record resolves, with tables, id columns and the
    change-cursor column (``updated_column``, contract C16, decision D4).

    The cursor is ``changed_at`` once ``lib migrate`` has filled it and
    ``updated_at`` before (``db.change_cursor``); without a *session* the
    pre-migrate answer is given.
    """
    from book_memex.db.change_cursor import EDIT_COLUMN, cursor_columns

    cursors = cursor_columns(session) if session is not None else {}
    kinds = []
    for kind, column in _record_key_columns().items():
        table = column.class_.__tablename__
        kinds.append({
            "kind": kind,
            "table": table,
            "id_column": column.property.columns[0].name,
            "updated_column": cursors.get(table, EDIT_COLUMN),
        })
    return {"kinds": kinds}


def list_changes_impl(
    session: Session,
    *,
    since: Optional[str] = None,
    limit: Optional[int] = None,
    cursor: Optional[str] = None,
) -> Dict[str, Any]:
    """What changed at or after ``since`` (contract C16 ``list_changes``):
    ``{"upserts", "tombstones", "next_cursor", "has_more"}``; see
    :mod:`book_memex.services.changes`."""
    from book_memex.services.changes import list_changes

    if cursor is not None and not isinstance(cursor, str):
        raise ValueError("cursor must be a string")
    return list_changes(session, since=since, limit=_clamp_limit(limit, "list_changes"),
                        cursor=cursor or None)


def _lookup(session: Session, kind: str, ident: str):
    """The record of *kind* with raw id *ident*, archived or not, or None.

    A book id merged into another book resolves to the surviving book
    (``book_aliases``; uri-scheme.md "Merged records")."""
    column = _record_key_columns()[kind]
    obj = session.query(column.class_).filter(column == ident).first()
    if obj is None and kind == "book":
        from book_memex.services.book_merge import resolve_alias

        obj = resolve_alias(session, ident)
    return obj


def get_record_impl(session: Session, *, uri: str) -> Dict[str, Any]:
    """Resolve a book-memex URI to its record (contract C13, C15).

    The result carries ``uri`` (canonical, no fragment), ``kind`` and, when
    the request had one, ``fragment``. For a book with a ``page=``,
    ``epubcfi(...)`` or ``offset=`` fragment it adds ``segment`` (bounded
    text at that position) or, when the position does not resolve,
    ``segment: null`` and ``segment_note``. Archived records resolve. A
    missing record returns ``{"status": "not_found", "uri": <as requested>}``;
    a malformed URI or an unknown kind raises ValueError.
    """
    parsed = parse_uri(uri)
    obj = _lookup(session, parsed.kind, parsed.id)
    if obj is None:
        return not_found(uri)
    if parsed.kind == "book":
        record = _book_to_dict(obj)
        if obj.unique_id != parsed.id:  # a merged-away id (book_aliases)
            record["merged_into"] = obj.uri
    elif parsed.kind == "marginalia":
        record = _marginalia_to_dict(obj)
    else:
        record = _reading_session_to_dict(obj)
    record["uri"] = build_uri(parsed.kind, parsed.id)
    if parsed.fragment is not None:
        record["fragment"] = parsed.fragment
        if parsed.kind == "book":
            from book_memex.services.fragment_resolver import resolve_fragment

            segment, note = resolve_fragment(session, obj, parsed.fragment)
            record["segment"] = segment
            if note:
                record["segment_note"] = note
    return record


#: The CLI's hard delete for any record kind. A literal ``<uri>``: refusal
#: text never pastes the caller's URI into a shell command (closure D13).
HARD_DELETE_COMMAND = "book-memex archive --hard <uri>"


def hard_delete_refusal(kind: str) -> str:
    """The error text for ``hard=true`` while hard delete over MCP is off.

    The same for every kind (*kind* is accepted for the callers' sake);
    it names no record."""
    return (
        f"hard delete over MCP is disabled. Use the CLI: `{HARD_DELETE_COMMAND}` "
        f"(a book's files stay on disk; `book-memex book delete <id> "
        f"--delete-files` removes them). To allow it here, start the server "
        f"with {HARD_DELETE_ENV}=1 in its environment."
    )


def merged_into(parsed, obj) -> Optional[str]:
    """The surviving book's URI when *parsed* names a merged-away book id
    that :func:`_lookup` followed through ``book_aliases``, else None."""
    if parsed.kind == "book" and obj.unique_id != parsed.id:
        return obj.uri
    return None


def alias_hard_delete_refusal(canonical: str) -> str:
    """The error text for a hard delete through a merged-away book URI.

    Alias following is for reads (uri-scheme.md "Merged records"). The
    survivor holds both books' files, notes and sessions, so a hard delete
    must name it by its own URI. The canonical URI is shown with ``repr``
    and is not part of a suggested command (closure D13)."""
    return (
        f"this URI names a book that was merged into {canonical!r}; a hard delete "
        "only takes a book's own URI. Deleting the surviving book also deletes "
        "everything merged into it. Nothing was deleted."
    )


def archive_record_impl(
    session: Session, *, uri: str, hard: bool = False, allow_hard: bool = False,
) -> Dict[str, Any]:
    """Soft-delete (archive) any record, or hard-delete it (contract C18).

    Returns ``{"uri", "archived_at"}``; with ``hard`` (only when
    *allow_hard*), ``{"uri", "deleted": true}`` after writing a tombstone.
    Archiving is idempotent: an archived record keeps its first
    ``archived_at``. A missing record returns the C13 not-found payload.
    Archiving through a merged-away book URI archives the surviving book
    (reversible; the result names it); a hard delete through one raises
    ValueError and deletes nothing (closure review F1).
    """
    parsed = parse_uri(uri)
    obj = _lookup(session, parsed.kind, parsed.id)
    if obj is None:
        return not_found(uri)
    canonical = obj.uri  # the surviving book's URI for a merged-away id
    if hard:
        if not allow_hard:
            raise PermissionError(hard_delete_refusal(parsed.kind))
        survivor = merged_into(parsed, obj)
        if survivor is not None:
            raise ValueError(alias_hard_delete_refusal(survivor))
        if parsed.kind == "book":
            from book_memex.services.book_lifecycle import hard_delete_book

            hard_delete_book(session, obj)
        elif parsed.kind == "marginalia":
            MarginaliaService(session).hard_delete(obj)
        else:
            ReadingSessionService(session).hard_delete(obj)
        return {"uri": canonical, "deleted": True}
    if parsed.kind == "book":
        from book_memex.services.book_lifecycle import archive_book

        archive_book(session, obj)
    elif parsed.kind == "marginalia":
        MarginaliaService(session).archive(obj)
    else:
        ReadingSessionService(session).archive(obj)
    return {"uri": canonical, "archived_at": _ts(obj.archived_at)}


def restore_record_impl(session: Session, *, uri: str) -> Dict[str, Any]:
    """Restore an archived record of any kind (contract C18).

    Returns ``{"uri", "archived_at": null}``; restoring a live record is a
    no-op. A missing record returns the C13 not-found payload.
    """
    parsed = parse_uri(uri)
    obj = _lookup(session, parsed.kind, parsed.id)
    if obj is None:
        return not_found(uri)
    canonical = obj.uri  # the surviving book's URI for a merged-away id
    if parsed.kind == "book":
        from book_memex.services.book_lifecycle import restore_book

        restore_book(session, obj)
    elif parsed.kind == "marginalia":
        MarginaliaService(session).restore(obj)
    else:
        ReadingSessionService(session).restore(obj)
    return {"uri": canonical, "archived_at": None}


# ---------------------------------------------------------------------------
# Marginalia (C18)
# ---------------------------------------------------------------------------


def _resolve_book_uris(session: Session, book_uris: List[str]) -> List[int]:
    """Parse book URIs and return their Integer IDs.

    Raises ValueError on an invalid/non-book URI and LookupError if a
    URI does not resolve to an existing Book row.
    """
    ids: List[int] = []
    for u in book_uris:
        try:
            parsed = parse_uri(u)
        except InvalidUriError as e:
            raise ValueError(f"invalid URI {u!r}: {e}") from e
        if parsed.kind != "book":
            raise ValueError(f"expected a book URI, got {parsed.kind!r}: {u}")
        book = _lookup(session, "book", parsed.id)
        if book is None:
            raise LookupError(f"Book not found: {u}")
        ids.append(book.id)
    return ids


def _targets_to_book_ids(
    session: Session, target_uris: List[str],
) -> Tuple[List[int], Optional[Dict[str, str]]]:
    """Book ids for *target_uris*, or the not-found payload of the first URI
    that names no book. Notes here attach to books only."""
    if not isinstance(target_uris, list) or not all(isinstance(u, str) for u in target_uris):
        raise ValueError("target_uris must be a list of book-memex://book/<id> URIs")
    ids: List[int] = []
    for uri in target_uris:
        book, missing = _resolve_book_ref(session, book_uri=uri)
        if missing:
            return [], missing
        if book.id not in ids:
            ids.append(book.id)
    return ids, None


def _pick(new_name: str, new: Any, old_name: str, old: Any) -> Any:
    """A C18 argument and its deprecated alias: either one, or both if equal."""
    if new is not None and old is not None and new != old:
        raise ValueError(f"{old_name} is a deprecated alias of {new_name}; pass one of them")
    return new if new is not None else old


def _extract_uuid(value: str, expected_kind: str) -> str:
    """Accept either a bare uuid or a full book-memex://<kind>/<uuid> URI.

    Returns the bare uuid. Raises ValueError on malformed input or wrong kind.
    LLM clients routinely pass URIs from earlier responses; MCP tools that
    take a `uuid` parameter should run inputs through this helper so both
    forms work.
    """
    if not isinstance(value, str):
        raise ValueError(f"expected string, got {type(value).__name__}")
    if not value.startswith("book-memex://"):
        return value
    try:
        parsed = parse_uri(value)
    except InvalidUriError as exc:
        raise ValueError(f"invalid URI {value!r}: {exc}") from exc
    if parsed.kind != expected_kind:
        raise ValueError(
            f"expected a {expected_kind!r} URI, got {parsed.kind!r}: {value}"
        )
    return parsed.id


def add_marginalia_impl(
    session: Session,
    *,
    target_uris: Optional[List[str]] = None,
    body: Optional[str] = None,
    highlighted_text: Optional[str] = None,
    page_number: Optional[int] = None,
    position: Optional[Dict[str, Any]] = None,
    category: Optional[str] = None,
    color: Optional[str] = None,
    pinned: bool = False,
    book_uris: Optional[List[str]] = None,
    content: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a note linked to 0 or more books by URI (contract C18).

    ``target_uris`` and ``body`` are the contract names; ``book_uris`` and
    ``content`` are their deprecated aliases. No targets makes a collection
    note. Returns the note as get_record would (it includes ``id`` and
    ``uri``), or the not-found payload of a target URI that names no book.
    """
    targets = _pick("target_uris", target_uris, "book_uris", book_uris) or []
    text_body = _pick("body", body, "content", content)
    book_ids, missing = _targets_to_book_ids(session, targets)
    if missing:
        return missing
    svc = MarginaliaService(session)
    m = svc.create(
        content=text_body,
        highlighted_text=highlighted_text,
        book_ids=book_ids,
        page_number=page_number,
        position=position,
        category=category,
        color=color,
        pinned=pinned,
    )
    return _marginalia_to_dict(m)


_SCOPES = ("highlight", "book_note", "collection_note", "cross_book_note")


def list_marginalia_impl(
    session: Session,
    *,
    target_uri: Optional[str] = None,
    since: Optional[str] = None,
    scope: Optional[str] = None,
    include_archived: bool = False,
    limit: Optional[int] = None,
    offset: Optional[int] = None,
    book_id: Optional[int] = None,
) -> Dict[str, Any]:
    """List notes (contract C18, C23).

    With ``target_uri`` (a book URI; ``book_id`` is the deprecated integer
    form) only that book's notes, in reading order (pinned, page, newest);
    without it every note, most recently changed first (before contract v2
    the no-target call listed collection notes only: ``scope=
    "collection_note"`` gives that list). Without a target and without
    ``include_archived``, notes whose linked books are all archived are left
    out with them. ``since`` keeps notes created or updated at or after that
    ISO 8601 time. ``scope`` filters by highlight, book_note,
    collection_note or cross_book_note.
    Returns ``{"marginalia": [...], "has_more", "next_offset"?}``.
    """
    from book_memex.services.activity import (
        marginalia_scope_sql, note_hidden_with_books_sql, parse_since,
    )

    lim = _clamp_limit(limit, "list_marginalia")
    off = _clamp_offset(offset)
    if scope is not None and scope not in _SCOPES:
        raise ValueError(f"scope must be one of {', '.join(_SCOPES)}, got {scope!r}")
    book, missing = _resolve_book_ref(session, target_uri, book_id, required=False)
    if missing:
        return missing

    q = session.query(Marginalia)
    if book is not None:
        q = q.join(marginalia_books).filter(marginalia_books.c.book_id == book.id)
    if not include_archived:
        q = q.filter(Marginalia.archived_at.is_(None))
        if book is None:
            q = q.filter(text("NOT " + note_hidden_with_books_sql("marginalia")))
    if scope is not None:
        q = q.filter(text(marginalia_scope_sql("marginalia") + " = :scope")
                     .bindparams(scope=scope))
    since_text = parse_since(since)
    if since_text is not None:
        q = q.filter(text(
            "(julianday(marginalia.created_at) >= julianday(:since) "
            "OR julianday(marginalia.updated_at) >= julianday(:since))"
        ).bindparams(since=since_text))
    if book is not None:
        q = q.order_by(
            Marginalia.pinned.desc(),
            Marginalia.page_number.asc().nulls_last(),
            Marginalia.created_at.desc(),
            Marginalia.id.desc(),
        )
    else:
        q = q.order_by(
            text("julianday(coalesce(marginalia.updated_at, marginalia.created_at)) DESC"),
            Marginalia.id.desc(),
        )
    rows = q.offset(off).limit(lim + 1).all()
    return _page("marginalia", [_marginalia_to_dict(m) for m in rows], lim, off)


def get_marginalia_impl(session: Session, *, uuid: str) -> Dict[str, Any]:
    """Deprecated (use get_record): a note by uuid or by its full URI."""
    lookup = _extract_uuid(uuid, "marginalia")
    svc = MarginaliaService(session)
    m = svc.get_by_uuid(lookup)
    if m is None:
        raise LookupError(f"Marginalia {uuid} not found")
    return _marginalia_to_dict(m)


def update_marginalia_impl(
    session: Session,
    *,
    id_or_uri: Optional[str] = None,
    body: Optional[str] = None,
    highlighted_text: Optional[str] = None,
    category: Optional[str] = None,
    color: Optional[str] = None,
    pinned: Optional[bool] = None,
    page_number: Optional[int] = None,
    position: Optional[Dict[str, Any]] = None,
    target_uris: Optional[List[str]] = None,
    uuid: Optional[str] = None,
    content: Optional[str] = None,
) -> Dict[str, Any]:
    """Edit a note (contract C18). Fields left out (null) stay as they are;
    ``target_uris`` replaces the linked books. ``uuid`` and ``content`` are
    deprecated aliases of ``id_or_uri`` and ``body``. Returns the note as
    get_record would, or the not-found payload for a missing note or
    target."""
    ref = _pick("id_or_uri", id_or_uri, "uuid", uuid)
    if ref is None:
        raise ValueError("id_or_uri is required")
    new_body = _pick("body", body, "content", content)
    lookup = _extract_uuid(ref, "marginalia")
    svc = MarginaliaService(session)
    m = svc.get_by_uuid(lookup)
    if m is None:
        return not_found(ref if "://" in ref else build_uri("marginalia", ref))
    book_ids: Optional[List[int]] = None
    if target_uris is not None:
        book_ids, missing = _targets_to_book_ids(session, target_uris)
        if missing:
            return missing
    if new_body is not None:
        m.content = new_body
    if highlighted_text is not None:
        m.highlighted_text = highlighted_text
    if category is not None:
        m.category = category
    if color is not None:
        m.color = color
    if pinned is not None:
        m.pinned = pinned
    if page_number is not None:
        m.page_number = page_number
    if position is not None:
        m.position = position
    if book_ids is not None:
        m.books = [session.get(Book, bid) for bid in book_ids]
        # A link change alone does not touch the row; bump the change time.
        from book_memex.db.models import utc_now

        m.updated_at = utc_now()
    session.commit()
    return _marginalia_to_dict(m)


def delete_marginalia_impl(
    session: Session, *, uuid: str, hard: bool = False
) -> Dict[str, Any]:
    """Deprecated (use archive_record): archive or hard-delete a note."""
    lookup = _extract_uuid(uuid, "marginalia")
    svc = MarginaliaService(session)
    m = svc.get_by_uuid(lookup)
    if m is None:
        raise LookupError(f"Marginalia {uuid} not found")
    if hard:
        svc.hard_delete(m)
    else:
        svc.archive(m)
    return {"status": "ok", "uuid": m.uuid, "hard": hard}


def restore_marginalia_impl(session: Session, *, uuid: str) -> Dict[str, Any]:
    """Deprecated (use restore_record): restore an archived note."""
    lookup = _extract_uuid(uuid, "marginalia")
    svc = MarginaliaService(session)
    m = svc.get_by_uuid(lookup)
    if m is None:
        raise LookupError(f"Marginalia {uuid} not found")
    svc.restore(m)
    return _marginalia_to_dict(m)


# ---------------------------------------------------------------------------
# Reading sessions and progress
# ---------------------------------------------------------------------------


def start_reading_session_impl(
    session: Session,
    *,
    book_id: Optional[int] = None,
    book_uri: Optional[str] = None,
    start_anchor: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Start a reading session for a book (by URI, or the deprecated
    integer id)."""
    book, missing = _resolve_book_ref(session, book_uri, book_id)
    if missing:
        return missing
    svc = ReadingSessionService(session)
    rs = svc.start(book_id=book.id, start_anchor=start_anchor)
    return _reading_session_to_dict(rs)


def end_reading_session_impl(
    session: Session,
    *,
    uuid: str,
    end_anchor: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """End a reading session by uuid or URI. Idempotent: ending a session
    that is already ended returns it unchanged (except for an updated
    end_anchor if provided).
    """
    lookup = _extract_uuid(uuid, "reading")
    svc = ReadingSessionService(session)
    rs = svc.end(lookup, end_anchor=end_anchor)
    return _reading_session_to_dict(rs)


def list_reading_sessions_impl(
    session: Session,
    *,
    book_uri: Optional[str] = None,
    book_id: Optional[int] = None,
    since: Optional[str] = None,
    include_archived: bool = False,
    limit: Optional[int] = None,
    offset: Optional[int] = None,
) -> Dict[str, Any]:
    """Reading sessions, newest first (contract C23). With ``book_uri`` (or
    the deprecated ``book_id``) one book's; otherwise all, leaving out the
    sessions of archived books unless ``include_archived``. ``since`` keeps
    sessions started at or after that time. Returns
    ``{"reading_sessions": [...], "has_more", "next_offset"?}``."""
    from book_memex.services.activity import parse_since

    lim = _clamp_limit(limit, "list_reading_sessions")
    off = _clamp_offset(offset)
    book, missing = _resolve_book_ref(session, book_uri, book_id, required=False)
    if missing:
        return missing
    q = session.query(ReadingSession)
    if book is not None:
        q = q.filter(ReadingSession.book_id == book.id)
    if not include_archived:
        q = q.filter(ReadingSession.archived_at.is_(None))
        if book is None:
            q = q.join(Book, Book.id == ReadingSession.book_id).filter(
                Book.archived_at.is_(None))
    since_text = parse_since(since)
    if since_text is not None:
        q = q.filter(text("julianday(reading_sessions.start_time) >= julianday(:since)")
                     .bindparams(since=since_text))
    rows = (
        q.order_by(ReadingSession.start_time.desc(), ReadingSession.id.desc())
        .offset(off).limit(lim + 1).all()
    )
    return _page("reading_sessions", [_reading_session_to_dict(r) for r in rows], lim, off)


def delete_reading_session_impl(
    session: Session, *, uuid: str, hard: bool = False,
) -> Dict[str, Any]:
    """Deprecated (use archive_record): archive or hard-delete a session."""
    lookup = _extract_uuid(uuid, "reading")
    svc = ReadingSessionService(session)
    rs = svc.get_by_uuid(lookup)
    if rs is None:
        raise LookupError(f"ReadingSession {uuid} not found")
    if hard:
        svc.hard_delete(rs)
    else:
        svc.archive(rs)
    return {"status": "ok", "uuid": rs.uuid, "hard": hard}


def restore_reading_session_impl(
    session: Session, *, uuid: str,
) -> Dict[str, Any]:
    """Deprecated (use restore_record): restore an archived session."""
    lookup = _extract_uuid(uuid, "reading")
    svc = ReadingSessionService(session)
    rs = svc.get_by_uuid(lookup)
    if rs is None:
        raise LookupError(f"ReadingSession {uuid} not found")
    svc.restore(rs)
    return _reading_session_to_dict(rs)


def _progress_dict(book: Book, pm: Optional[PersonalMetadata]) -> Dict[str, Any]:
    return {
        "book_id": book.id,
        "book_uri": book.uri,
        "anchor": pm.progress_anchor if pm is not None else None,
        "percentage": (
            float(pm.reading_progress)
            if pm is not None and pm.reading_progress is not None else None
        ),
    }


def get_reading_progress_impl(
    session: Session, *, book_id: Optional[int] = None, book_uri: Optional[str] = None,
) -> Dict[str, Any]:
    """A book's current reading progress (anchor + percentage); nulls when
    nothing was recorded yet. An unknown book URI returns the not-found
    payload. An unknown integer ``book_id`` (the deprecated form) returns
    nulls with ``book_uri: null``, as that call always did (review F6)."""
    if book_uri is None and book_id is not None:
        if isinstance(book_id, bool) or not isinstance(book_id, int):
            raise ValueError("book_id must be an integer")
        if session.get(Book, book_id) is None:
            return {"book_id": book_id, "book_uri": None, "anchor": None, "percentage": None}
    book, missing = _resolve_book_ref(session, book_uri, book_id)
    if missing:
        return missing
    pm = session.query(PersonalMetadata).filter_by(book_id=book.id).first()
    return _progress_dict(book, pm)


def set_reading_progress_impl(
    session: Session,
    *,
    anchor: Dict[str, Any],
    book_id: Optional[int] = None,
    book_uri: Optional[str] = None,
    percentage: Optional[float] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Set a book's reading progress.

    Rejects backward progress (new percentage < current) with a ValueError
    unless force=True. Mirrors the POST/PATCH split in the REST API.
    ``percentage`` must be 0-100. Raises LookupError for an unknown integer
    ``book_id`` (instead of failing the PersonalMetadata insert on the
    foreign key); an unknown ``book_uri`` returns the not-found payload.
    """
    if percentage is not None and (
        isinstance(percentage, bool) or not isinstance(percentage, (int, float))
        or not 0 <= percentage <= 100
    ):
        raise ValueError(f"percentage must be from 0 to 100, got {percentage!r}")
    book, missing = _resolve_book_ref(session, book_uri, book_id)
    if missing:
        return missing
    pm = session.query(PersonalMetadata).filter_by(book_id=book.id).first()
    if pm is None:
        pm = PersonalMetadata(book_id=book.id)
        session.add(pm)
        session.flush()
    current_pct = pm.reading_progress or 0
    if (not force) and percentage is not None and percentage < current_pct:
        raise ValueError(
            f"Progress would go backwards: current={current_pct}, new={percentage}. "
            f"Pass force=True to override."
        )
    pm.progress_anchor = anchor
    if percentage is not None:
        pm.reading_progress = int(round(percentage))
    session.commit()
    return _progress_dict(book, pm)


# ---------------------------------------------------------------------------
# Search and reading (C22, C23)
# ---------------------------------------------------------------------------


def search_books_impl(
    session: Session,
    *,
    query: Optional[str] = None,
    author: Optional[str] = None,
    subject: Optional[str] = None,
    language: Optional[str] = None,
    format: Optional[str] = None,
    reading_status: Optional[str] = None,
    favorite: Optional[bool] = None,
    raw_fts: bool = False,
    include_archived: bool = False,
    limit: Optional[int] = None,
    offset: Optional[int] = None,
) -> Dict[str, Any]:
    """Find books by text and typed filters (see services.book_search).
    Returns ``{"books": [...], "has_more", "next_offset"?}``."""
    from book_memex.services.book_search import BookFilters, search_books

    lim = _clamp_limit(limit, "search_books")
    off = _clamp_offset(offset)
    books = search_books(
        session,
        query,
        filters=BookFilters(
            author=author, subject=subject, language=language, format=format,
            reading_status=reading_status, favorite=favorite,
        ),
        raw_fts=raw_fts,
        include_archived=include_archived,
        limit=lim,
        offset=off,
    )
    return _page("books", [_book_summary(b) for b in books], lim, off)


def search_content_impl(
    session: Session,
    *,
    query: str,
    book_uri: Optional[str] = None,
    raw_fts: bool = False,
    prefix: bool = False,
    include_archived: bool = False,
    limit: Optional[int] = None,
    offset: Optional[int] = None,
) -> Dict[str, Any]:
    """Full-text search over book passages (contract C22, C23).

    The words of *query* are matched literally (each a quoted FTS5 string,
    all of them required); ``prefix`` makes the last word a prefix;
    ``raw_fts`` passes FTS5 syntax through. Text with no words gives no
    hits. Each hit has ``uri`` (the book URI with the passage's fragment,
    which get_record resolves), ``book_uri``, ``snippet`` and its anchor.
    Returns ``{"hits": [...], "has_more", "next_offset"?}``, or the
    not-found payload for a ``book_uri`` that names no book.
    """
    lim = _clamp_limit(limit, "search_content")
    off = _clamp_offset(offset)
    if not isinstance(query, str):
        raise ValueError("query must be a string")
    expr = fts_query(query, raw=raw_fts, prefix=prefix)
    book, missing = _resolve_book_ref(session, book_uri, required=False)
    if missing:
        return missing
    if expr is None:
        return {"hits": [], "has_more": False}
    try:
        hits = search_content(
            session, expr, book_id=book.id if book is not None else None,
            limit=lim + 1, offset=off, include_archived=include_archived,
        )
    except OperationalError as exc:
        if raw_fts:
            raise ValueError(f"invalid FTS5 query: {exc.orig}") from None
        raise
    return _page("hits", hits, lim, off)


def _segment_dict(row: BookContent, fmt: str, book: Book) -> Dict[str, Any]:
    fragment = content_fragment(row.anchor, row.segment_type)
    return {
        "content_id": row.id,
        "book_uri": book.uri,
        "uri": f"{book.uri}#{fragment}" if fragment else book.uri,
        "format": fmt,
        "segment_type": row.segment_type,
        "segment_index": row.segment_index,
        "title": row.title,
        "anchor": row.anchor,
        "fragment": fragment,
        "start_page": row.start_page,
        "end_page": row.end_page,
        "extractor_version": row.extractor_version,
        "extraction_status": row.extraction_status,
    }


def get_segments_impl(
    session: Session,
    *,
    book_uri: Optional[str] = None,
    book_id: Optional[int] = None,
    segment_type: Optional[str] = None,
    start_index: Optional[int] = None,
    limit: Optional[int] = None,
    offset: Optional[int] = None,
    max_chars: Optional[int] = None,
    text_offset: int = 0,
    include_archived: bool = False,
) -> Dict[str, Any]:
    """A book's text, segment by segment (EPUB chapters, PDF pages, a
    TXT file), in a stable order: file, segment type, segment index.

    Bounded twice: ``limit`` segments and ``max_chars`` characters of text
    per call. A segment longer than what is left of the budget ends the
    page: it comes back cut (``truncated: true``) when it is the first one,
    and ``next_offset`` plus ``next_text_offset`` say where to continue
    (pass them back as ``offset`` and ``text_offset``). Empty for an
    archived book unless ``include_archived``. Returns
    ``{"segments": [...], "has_more", "next_offset"?, "next_text_offset"?}``.
    """
    lim = _clamp_limit(limit, "get_segments")
    off = _clamp_offset(offset)
    default_budget, low, high = SEGMENT_TEXT_BUDGET
    if max_chars is None:
        budget = default_budget
    elif isinstance(max_chars, bool) or not isinstance(max_chars, int):
        raise ValueError("max_chars must be an integer")
    else:
        budget = max(low, min(max_chars, high))
    first_text_offset = _clamp_offset(text_offset)
    book, missing = _resolve_book_ref(session, book_uri, book_id)
    if missing:
        return missing

    q = (
        session.query(BookContent, File.format)
        .join(File, File.id == BookContent.file_id)
        .filter(File.book_id == book.id)
    )
    if not include_archived:
        if book.archived_at is not None:
            return {"segments": [], "has_more": False}
        q = q.filter(BookContent.archived_at.is_(None), File.archived_at.is_(None))
    if segment_type is not None:
        q = q.filter(BookContent.segment_type == segment_type)
    if start_index is not None:
        q = q.filter(BookContent.segment_index >= start_index)
    rows = (
        q.order_by(File.id, BookContent.segment_type, BookContent.segment_index, BookContent.id)
        .offset(off).limit(lim + 1).all()
    )

    out: List[Dict[str, Any]] = []
    result: Dict[str, Any] = {}
    for i, (row, fmt) in enumerate(rows[:lim]):
        full = row.content or ""
        start = min(first_text_offset, len(full)) if i == 0 else 0
        remaining = full[start:]
        seg = _segment_dict(row, fmt, book)
        seg["text_length"] = len(full)
        if start:
            seg["text_offset"] = start
        if len(remaining) > budget:
            if out:  # leave it whole for the next call
                result = {"has_more": True, "next_offset": off + i}
                break
            seg["text"] = remaining[:budget]
            seg["truncated"] = True
            out.append(seg)
            result = {"has_more": True, "next_offset": off + i,
                      "next_text_offset": start + budget}
            break
        seg["text"] = remaining
        seg["truncated"] = False
        budget -= len(remaining)
        out.append(seg)
    else:
        result = {"has_more": len(rows) > lim}
        if result["has_more"]:
            result["next_offset"] = off + lim
    return {"segments": out, **result}


def _content_row_to_dict(row, *, include_text: bool = False) -> Dict[str, Any]:
    """Shape a BookContent ORM row as a dict (deprecated get_segment)."""
    book_uri = None
    book_id = None
    if row.file and row.file.book:
        book = row.file.book
        book_uri = book.uri
        book_id = book.id
    d: Dict[str, Any] = {
        "content_id": row.id,
        "book_id": book_id,
        "book_uri": book_uri,
        "segment_type": row.segment_type,
        "segment_index": row.segment_index,
        "title": row.title,
        "anchor": row.anchor,
        "start_page": row.start_page,
        "end_page": row.end_page,
        "extractor_version": row.extractor_version,
        "extraction_status": row.extraction_status,
    }
    if include_text:
        d["text"] = row.content
    return d


# Snippet and fragment helpers now live with the shared content search
# (services/content_search.py); these names are kept for existing importers.
_content_fragment = content_fragment
_make_snippet_mcp = make_snippet


def search_book_content_impl(
    session: Session, *, book_id: int, query: str,
    limit: int = 20, advanced: bool = False, include_archived: bool = False,
) -> List[Dict[str, Any]]:
    """Deprecated (use search_content with book_uri): FTS5 search within one
    book, as a plain list. ``limit`` clamps to 1..100."""
    if not query or not query.strip():
        raise ValueError("query is required")
    fts = safe_fts_query(query, advanced=advanced)
    if not fts:
        raise ValueError("query resolves to empty FTS5 expression")
    return search_content(
        session, fts, book_id=book_id,
        limit=_clamp_limit(limit, "search_content"),
        include_archived=include_archived,
    )


def search_library_content_impl(
    session: Session, *, query: str, limit: int = 20, advanced: bool = False,
    include_archived: bool = False,
) -> List[Dict[str, Any]]:
    """Deprecated (use search_content): FTS5 search across every live book,
    as a plain list. ``limit`` clamps to 1..100."""
    if not query or not query.strip():
        raise ValueError("query is required")
    fts = safe_fts_query(query, advanced=advanced)
    if not fts:
        raise ValueError("query resolves to empty FTS5 expression")
    return search_content(
        session, fts, book_id=None,
        limit=_clamp_limit(limit, "search_content"),
        include_archived=include_archived,
    )


def _segment_query(session: Session, book_id: int, include_archived: bool):
    """BookContent rows of one book, hiding archived segments, files and
    books unless ``include_archived``."""
    q = (
        session.query(BookContent)
        .join(BookContent.file)
        .join(File.book)
        .filter(File.book_id == book_id)
    )
    if not include_archived:
        q = q.filter(
            BookContent.archived_at.is_(None),
            File.archived_at.is_(None),
            Book.archived_at.is_(None),
        )
    return q


def get_segment_impl(
    session: Session, *, book_id: int, segment_type: str, segment_index: int,
    include_archived: bool = False,
) -> Dict[str, Any]:
    """Deprecated (use get_segments): one BookContent row by (book, type,
    index). Raises LookupError, also for a soft-deleted book unless
    ``include_archived``."""
    row = (
        _segment_query(session, book_id, include_archived)
        .filter(
            BookContent.segment_type == segment_type,
            BookContent.segment_index == segment_index,
        )
        .first()
    )
    if row is None:
        raise LookupError(
            f"segment not found: book_id={book_id} type={segment_type} index={segment_index}"
        )
    return _content_row_to_dict(row, include_text=True)


# ---------------------------------------------------------------------------
# Timeline and library health
# ---------------------------------------------------------------------------


def recent_activity_impl(
    session: Session,
    *,
    since: Optional[str] = None,
    kinds: Optional[List[str]] = None,
    include_archived: bool = False,
    limit: Optional[int] = None,
    offset: Optional[int] = None,
) -> Dict[str, Any]:
    """What happened in the library, newest first: books added, notes
    created and edited, reading sessions started and ended (and, with
    ``include_archived``, archive events). Returns
    ``{"events": [...], "has_more", "next_offset"?}``."""
    from book_memex.services.activity import recent_activity

    lim = _clamp_limit(limit, "recent_activity")
    off = _clamp_offset(offset)
    events = recent_activity(
        session, since=since, kinds=kinds, include_archived=include_archived,
        limit=lim, offset=off,
    )
    return _page("events", events, lim, off)


def library_stats_impl(session: Session) -> Dict[str, Any]:
    """Counts of live and archived books, files, notes and sessions, and how
    much of the library the content index covers."""
    from book_memex.services.activity import library_stats

    return library_stats(session)
