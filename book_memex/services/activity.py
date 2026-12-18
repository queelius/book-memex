"""Reading-life timeline and library health for the MCP tools
``recent_activity`` and ``library_stats``.

All times this archive writes are naive UTC (``models.utc_now``). The
timeline reports them in the contract's form ``YYYY-MM-DDTHH:MM:SS.ffffffZ``
(C17), and a caller's ``since`` is compared through ``julianday()``, so any
ISO 8601 time with ``Z`` or an offset works (a naive one is taken as UTC).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

from ..db.models import utc_stamp

#: Event sources of the timeline, by record kind.
ACTIVITY_KINDS = ("book", "marginalia", "reading")

#: Characters of a note's text shown in a timeline entry.
SUMMARY_CHARS = 160

# One SELECT per (kind, event). Columns: kind, event, at, id, label, book_uid.
# ``archived`` events are only listed with include_archived (an archived
# record is hidden otherwise).
_EVENTS = {
    "book": [
        ("added", "b.created_at", "1=1"),
        ("archived", "b.archived_at", "b.archived_at IS NOT NULL"),
    ],
    "marginalia": [
        ("created", "m.created_at", "1=1"),
        ("updated", "m.updated_at",
         "m.updated_at IS NOT NULL AND julianday(m.updated_at) - julianday(m.created_at) > 1.0/86400"
         # An archive also bumps updated_at; that is the "archived" event.
         " AND (m.archived_at IS NULL"
         " OR abs(julianday(m.updated_at) - julianday(m.archived_at)) > 1.0/86400)"),
        ("archived", "m.archived_at", "m.archived_at IS NOT NULL"),
    ],
    "reading": [
        ("started", "r.start_time", "1=1"),
        ("ended", "r.end_time", "r.end_time IS NOT NULL"),
        ("archived", "r.archived_at", "r.archived_at IS NOT NULL"),
    ],
}

def note_hidden_with_books_sql(alias: str = "m") -> str:
    """SQL true when the note *alias* links at least one book and every
    linked book is archived: the note is hidden with its books unless the
    caller asks for archived rows (review F4). A collection note (no book)
    and a note whose book was hard-deleted (``orphan_book_uris``) are not."""
    linked = ("SELECT 1 FROM marginalia_books mb JOIN books bk ON bk.id = mb.book_id "
              f"WHERE mb.marginalia_id = {alias}.id")
    return f"(EXISTS ({linked}) AND NOT EXISTS ({linked} AND bk.archived_at IS NULL))"


def live_note_sql(alias: str = "m") -> str:
    """SQL for a note listed by default: not archived, not hidden with its books."""
    return f"({alias}.archived_at IS NULL AND NOT {note_hidden_with_books_sql(alias)})"


def _first_book_sql(live_only: bool) -> str:
    live = " AND bk.archived_at IS NULL" if live_only else ""
    return ("(SELECT bk.unique_id FROM marginalia_books mb JOIN books bk ON bk.id = mb.book_id "
            f"WHERE mb.marginalia_id = m.id{live} ORDER BY bk.id LIMIT 1)")


# kind -> (FROM clause, id column, label, book id column, book id column when
# archived rows are hidden, conditions that hide archived rows). A reading
# session of an archived book and a note whose books are all archived are
# hidden with the book: the book's title and URI must not surface (review F4).
_SOURCES = {
    "book": ("FROM books b", "b.unique_id", "b.title", "b.unique_id", "b.unique_id",
             ("b.archived_at IS NULL",)),
    "marginalia": (
        "FROM marginalia m",
        "m.uuid",
        "coalesce(m.content, m.highlighted_text)",
        _first_book_sql(False),
        _first_book_sql(True),
        ("m.archived_at IS NULL", f"NOT {note_hidden_with_books_sql('m')}"),
    ),
    "reading": (
        "FROM reading_sessions r JOIN books rb ON rb.id = r.book_id",
        "r.uuid",
        "rb.title",
        "rb.unique_id",
        "rb.unique_id",
        ("r.archived_at IS NULL", "rb.archived_at IS NULL"),
    ),
}


def parse_since(since: Optional[str]) -> Optional[str]:
    """Normalize a caller's ISO 8601 time to naive-UTC text for julianday().

    Raises ValueError for text that is not an ISO 8601 date or time.
    """
    if since is None or not str(since).strip():
        return None
    raw = str(since).strip()
    candidate = raw[:-1] + "+00:00" if raw[-1:] in ("Z", "z") else raw
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        raise ValueError(f"since: expected an ISO 8601 date or time, got {since!r}") from None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.strftime("%Y-%m-%d %H:%M:%S.%f")


def _to_stamp(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return utc_stamp(value)
    try:
        return utc_stamp(datetime.fromisoformat(str(value)))
    except ValueError:
        return str(value)


def recent_activity(
    session: Session,
    *,
    since: Optional[str] = None,
    kinds: Optional[Iterable[str]] = None,
    include_archived: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    """Timeline events, newest first: at most ``limit + 1`` of them (the
    caller uses the extra one to report ``has_more``).

    Each event: ``{"at", "kind", "event", "uri", "label", "book_uri"}``.
    ``label`` is the book title, or the first characters of a note. Without
    ``include_archived``, archived records are left out, and so are the
    reading sessions of archived books and notes whose books are all
    archived; a note's ``book_uri`` is then its first live book.
    """
    wanted = list(ACTIVITY_KINDS) if not kinds else list(dict.fromkeys(kinds))
    unknown = [k for k in wanted if k not in ACTIVITY_KINDS]
    if unknown:
        raise ValueError(
            f"unknown kinds {unknown}; choose from {', '.join(ACTIVITY_KINDS)}"
        )
    since_text = parse_since(since)
    params: Dict[str, Any] = {"limit": limit + 1, "offset": offset}
    if since_text is not None:
        params["since"] = since_text

    parts = []
    for kind in wanted:
        source, id_col, label_col, book_all, book_live, live_conds = _SOURCES[kind]
        book_col = book_all if include_archived else book_live
        for event, at_col, cond in _EVENTS[kind]:
            if event == "archived" and not include_archived:
                continue
            where = [cond]
            if not include_archived:
                where.extend(live_conds)
            if since_text is not None:
                where.append(f"julianday({at_col}) >= julianday(:since)")
            parts.append(
                f"SELECT '{kind}' AS kind, '{event}' AS event, {at_col} AS at, "
                f"{id_col} AS rid, {label_col} AS label, {book_col} AS book_uid "
                f"{source} WHERE {' AND '.join(where)}"
            )
    if not parts:
        return []
    # A compound SELECT may only ORDER BY result columns, so sort outside it.
    sql = (
        "SELECT * FROM (" + " UNION ALL ".join(parts) + ") AS ev"
        + " ORDER BY julianday(ev.at) DESC, ev.kind, ev.rid, ev.event"
        + " LIMIT :limit OFFSET :offset"
    )
    from ..core.uri import build_uri

    events: List[Dict[str, Any]] = []
    for row in session.execute(text(sql), params):
        label = row.label
        if row.kind == "marginalia" and isinstance(label, str) and len(label) > SUMMARY_CHARS:
            label = label[:SUMMARY_CHARS] + "..."
        events.append({
            "at": _to_stamp(row.at),
            "kind": row.kind,
            "event": row.event,
            "uri": build_uri(row.kind, row.rid),
            "label": label,
            "book_uri": build_uri("book", row.book_uid) if row.book_uid else None,
        })
    return events


def _scalar(session: Session, sql: str, **params) -> Any:
    return session.execute(text(sql), params).scalar()


def _table_exists(session: Session, name: str) -> bool:
    return bool(_scalar(
        session,
        "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = :n",
        n=name,
    ))


#: SQL for a marginalia row's scope (``Marginalia.scope``), over ``marginalia m``.
#: A JSON column stores Python ``None`` as the text 'null', so both count as
#: "no position".
def marginalia_scope_sql(alias: str = "m") -> str:
    """SQL for ``Marginalia.scope`` (a Python property) over the marginalia
    row named *alias*. A JSON ``position`` of None is stored as the text
    ``'null'``, which counts as no position. A linked book that was
    hard-deleted still counts (``orphan_book_uris``, book-A-B15)."""
    links = (f"((SELECT COUNT(*) FROM marginalia_books mb WHERE mb.marginalia_id = {alias}.id)"
             f" + COALESCE(json_array_length({alias}.orphan_book_uris), 0))")
    located = (f"({alias}.page_number IS NOT NULL OR "
               f"({alias}.position IS NOT NULL AND {alias}.position != 'null'))")
    return (
        f"CASE WHEN {links} = 0 THEN 'collection_note' "
        f"WHEN {links} = 1 AND {located} THEN 'highlight' "
        f"WHEN {links} = 1 THEN 'book_note' ELSE 'cross_book_note' END"
    )


MARGINALIA_SCOPE_SQL = marginalia_scope_sql("m")


def library_stats(session: Session) -> Dict[str, Any]:
    """Counts an agent (or ``memex doctor``) can read cheaply.

    Live means ``archived_at IS NULL`` (for files, segments and reading
    sessions, also a live book; for notes, not hidden with their books, see
    :func:`note_hidden_with_books_sql`); ``archived`` counts the rest, so
    live plus archived is the total. ``content_index`` reports coverage of the per-segment index that
    ``search_content``, ``get_segments`` and fragment resolution read, and of
    the metadata index ``books_fts``; ``legacy_chunks_present`` flags the
    pre-2026 ``text_chunks`` table that the content-index repair replaces
    (audit book-A-B2).
    """
    rows = lambda sql, **p: session.execute(text(sql), p).all()  # noqa: E731
    live_book = "b.archived_at IS NULL"

    books = {
        "live": _scalar(session, f"SELECT COUNT(*) FROM books b WHERE {live_book}"),
        "archived": _scalar(session, "SELECT COUNT(*) FROM books WHERE archived_at IS NOT NULL"),
    }
    languages = rows(
        f"SELECT coalesce(b.language, '') AS k, COUNT(*) AS n FROM books b WHERE {live_book} "
        "GROUP BY k ORDER BY n DESC, k LIMIT 25"
    )
    status = rows(
        "SELECT coalesce(pm.reading_status, 'unread') AS k, COUNT(*) AS n FROM books b "
        f"LEFT JOIN personal_metadata pm ON pm.book_id = b.id WHERE {live_book} "
        "GROUP BY k ORDER BY n DESC, k"
    )
    favorites = _scalar(
        session,
        "SELECT COUNT(*) FROM books b JOIN personal_metadata pm ON pm.book_id = b.id "
        f"WHERE {live_book} AND pm.favorite = 1",
    )
    formats = rows(
        "SELECT lower(f.format) AS k, COUNT(*) AS n FROM files f JOIN books b ON b.id = f.book_id "
        f"WHERE f.archived_at IS NULL AND {live_book} GROUP BY k ORDER BY n DESC, k"
    )
    live_files = sum(n for _, n in formats)

    scopes = rows(
        f"SELECT {MARGINALIA_SCOPE_SQL} AS k, COUNT(*) AS n FROM marginalia m "
        f"WHERE {live_note_sql('m')} GROUP BY k ORDER BY k"
    )
    live_notes = sum(n for _, n in scopes)
    marginalia = {
        "live": live_notes,
        "archived": _scalar(session, "SELECT COUNT(*) FROM marginalia") - live_notes,
        "by_scope": {k: n for k, n in scopes},
    }
    live_session = "r.archived_at IS NULL AND rb.archived_at IS NULL"
    sessions_from = "FROM reading_sessions r JOIN books rb ON rb.id = r.book_id"
    live_sessions = _scalar(session, f"SELECT COUNT(*) {sessions_from} WHERE {live_session}")
    reading = {
        "live": live_sessions,
        "archived": _scalar(session, "SELECT COUNT(*) FROM reading_sessions") - live_sessions,
        "open": _scalar(
            session,
            f"SELECT COUNT(*) {sessions_from} WHERE {live_session} AND r.end_time IS NULL",
        ),
    }

    files_indexed = _scalar(
        session,
        "SELECT COUNT(*) FROM files f JOIN books b ON b.id = f.book_id "
        f"WHERE f.archived_at IS NULL AND {live_book} "
        "AND EXISTS (SELECT 1 FROM book_content bc WHERE bc.file_id = f.id)",
    )
    books_indexed = _scalar(
        session,
        f"SELECT COUNT(*) FROM books b WHERE {live_book} AND EXISTS ("
        "SELECT 1 FROM files f JOIN book_content bc ON bc.file_id = f.id "
        "WHERE f.book_id = b.id AND f.archived_at IS NULL)",
    )
    content_index: Dict[str, Any] = {
        "segments": _scalar(session, "SELECT COUNT(*) FROM book_content"),
        "live_files_with_segments": files_indexed,
        "live_files_without_segments": live_files - files_indexed,
        "live_books_with_segments": books_indexed,
        "live_books_without_segments": books["live"] - books_indexed,
        "legacy_chunks_present": bool(
            _table_exists(session, "text_chunks")
            and _scalar(session, "SELECT EXISTS (SELECT 1 FROM text_chunks)")
        ),
    }
    if _table_exists(session, "books_fts"):
        content_index["live_books_without_metadata_index"] = _scalar(
            session,
            f"SELECT COUNT(*) FROM books b WHERE {live_book} "
            "AND b.id NOT IN (SELECT book_id FROM books_fts WHERE book_id IS NOT NULL)",
        )
    tombstones = (
        _scalar(session, "SELECT COUNT(*) FROM tombstones")
        if _table_exists(session, "tombstones") else 0
    )
    return {
        "books": {**books, "favorites": favorites},
        "reading_status": {k: n for k, n in status},
        "languages": {k: n for k, n in languages},
        "files": {"live": live_files, "by_format": {k: n for k, n in formats}},
        "marginalia": marginalia,
        "reading_sessions": reading,
        "content_index": content_index,
        "tombstones": tombstones,
    }
