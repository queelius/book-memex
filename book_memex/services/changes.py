"""What changed since a time: the optional ``list_changes`` tool (memex
contract C16).

One stream of items ordered by ``(time, uri)``:

* an **upsert** per book, note and reading session written at or after
  ``since`` (archived ones included; ``archived_at`` says so):
  ``{"uri", "kind", "updated_at", "archived_at"}``. ``updated_at`` here is
  the row's change time, the column ``get_record_kinds`` declares
  (``db.change_cursor``): ``changed_at`` once ``lib migrate`` has stamped
  it, else the edit time with the fallbacks the records use (a note's
  ``created_at``; a session's ``end_time``, then ``start_time``);
* a **tombstone** per hard-deleted URI (``tombstones``) deleted at or after
  ``since``: ``{"uri", "kind", "deleted_at"}``.

``since`` is any ISO 8601 time (``Z``, an offset, or naive taken as UTC) and
is compared through ``julianday()`` (C17). A page holds ``limit`` items;
``next_cursor`` (opaque) continues after the last one, so items written
while a caller pages are not skipped: they sort after the cursor.
"""
from __future__ import annotations

import base64
import json
from typing import Any, Dict, Optional, Tuple

from sqlalchemy import text
from sqlalchemy.orm import Session

from ..db.change_cursor import CHANGE_COLUMN, cursor_column
from .activity import _to_stamp, parse_since

#: C23 bounds: (default, maximum) items per call.
LIST_CHANGES_LIMITS = (500, 5000)

# kind -> (table alias and FROM, id column, edit-time expression).
_KINDS = {
    "book": ("books b", "b", "b.unique_id", "b.updated_at"),
    "marginalia": ("marginalia m", "m", "m.uuid", "coalesce(m.updated_at, m.created_at)"),
    "reading": ("reading_sessions r", "r", "r.uuid",
                "coalesce(r.updated_at, r.end_time, r.start_time)"),
}


def encode_cursor(at: str, uri: str) -> str:
    raw = json.dumps({"t": at, "u": uri}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_cursor(cursor: str) -> Tuple[str, str]:
    """``(time, uri)`` of the last item a previous call returned."""
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
        at, uri = data["t"], data["u"]
        if not isinstance(at, str) or not isinstance(uri, str):
            raise TypeError
    except Exception:  # noqa: BLE001 - any malformed cursor is the caller's error
        raise ValueError("cursor: not a cursor this tool returned") from None
    return at, uri


def _table_exists(session: Session, name: str) -> bool:
    return bool(session.execute(
        text("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = :n"), {"n": name}
    ).first())


def list_changes(
    session: Session,
    *,
    since: Optional[str] = None,
    limit: int = LIST_CHANGES_LIMITS[0],
    cursor: Optional[str] = None,
) -> Dict[str, Any]:
    """Upserts and tombstones at or after ``since`` (see the module doc).

    ``limit`` must already be clamped. Raises ValueError for a ``since``
    that is not ISO 8601 or a cursor this tool did not return.
    """
    use_changed = cursor_column(session) == CHANGE_COLUMN
    parts = []
    for kind, (source, alias, id_col, edit_time) in _KINDS.items():
        at = f"coalesce({alias}.{CHANGE_COLUMN}, {edit_time})" if use_changed else edit_time
        # The id escaped as arkiv.kit.uri.quote_id does (% then #), so the
        # URI equals get_record's and sorts the same in SQL and in a cursor.
        uri = f"'book-memex://{kind}/' || replace(replace({id_col}, '%', '%25'), '#', '%23')"
        parts.append(
            f"SELECT '{kind}' AS kind, {uri} AS uri, "
            f"{at} AS at, {alias}.archived_at AS archived_at, 0 AS deleted FROM {source}"
        )
    if _table_exists(session, "tombstones"):
        parts.append(
            "SELECT kind, uri, deleted_at AS at, NULL AS archived_at, 1 AS deleted "
            "FROM tombstones"
        )

    where = ["ch.at IS NOT NULL"]
    params: Dict[str, Any] = {"limit": limit + 1}
    since_text = parse_since(since)
    if since_text is not None:
        where.append("julianday(ch.at) >= julianday(:since)")
        params["since"] = since_text
    if cursor:
        last_at, last_uri = decode_cursor(cursor)
        where.append(
            "(julianday(ch.at) > julianday(:last_at) "
            "OR (julianday(ch.at) = julianday(:last_at) AND ch.uri > :last_uri))"
        )
        params.update(last_at=last_at, last_uri=last_uri)

    sql = (
        "SELECT ch.kind, ch.uri, ch.at, ch.archived_at, ch.deleted FROM ("
        + " UNION ALL ".join(parts)
        + ") AS ch WHERE " + " AND ".join(where)
        + " ORDER BY julianday(ch.at), ch.uri LIMIT :limit"
    )
    rows = session.execute(text(sql), params).all()
    has_more = len(rows) > limit
    rows = rows[:limit]

    upserts, tombstones = [], []
    for row in rows:
        if row.deleted:
            tombstones.append({"uri": row.uri, "kind": row.kind,
                               "deleted_at": _to_stamp(row.at)})
        else:
            upserts.append({"uri": row.uri, "kind": row.kind,
                            "updated_at": _to_stamp(row.at),
                            "archived_at": _to_stamp(row.archived_at)})
    next_cursor = None
    if has_more and rows:
        last = rows[-1]
        next_cursor = encode_cursor(str(last.at), last.uri)
    return {"upserts": upserts, "tombstones": tombstones,
            "next_cursor": next_cursor, "has_more": has_more}
