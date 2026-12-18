"""Which column is the C16 change cursor of each record table.

Two times live on every record row (books, marginalia, reading_sessions):

* ``updated_at`` is the **edit time**: when the row's content was last
  edited, here or in the copy an arkiv bundle came from. ``import arkiv``
  and ``--merge`` write the bundle's time there, because the
  last-writer-wins comparison of the next merge reads it. That time is
  usually in the past, so it cannot be a change cursor: a sync that asks
  "what changed since T" would miss a note merged today with a June edit
  time (review F2, 2026-12-17).
* ``changed_at`` is the **change time**: when this archive last wrote the
  row (create, edit, link change, import, merge, archive, restore). It is
  stamped with the local UTC clock by the ORM (``models``: a column
  default, ``onupdate`` and a ``before_flush`` listener), never copied
  from a bundle.

``changed_at`` is added on open (nullable, like every additive column), so
rows not written since then hold NULL until ``book-memex lib migrate``
runs the heavy step :data:`CURSOR_STEP`, which sets every row's
``changed_at`` to the migrate time. Until that step is recorded the
declared cursor stays ``updated_at`` (the behaviour before this module),
so a sync never switches to a column with holes in it. The step stamps
*every* row, not only the NULL ones: a sync then re-reads each record once,
which also catches what the old cursor had missed (an earlier merge).
A new library records the step at creation and declares ``changed_at``
from the start.
"""
from __future__ import annotations

from typing import Any, Dict, Tuple

from sqlalchemy import text

#: Record tables that carry the two columns.
RECORD_TABLES: Tuple[str, ...] = ("books", "marginalia", "reading_sessions")

CHANGE_COLUMN = "changed_at"
EDIT_COLUMN = "updated_at"

#: The heavy step (``db.heavy_migrations``) that fills ``changed_at``.
CURSOR_STEP = "backfill_changed_at"


def cursor_column(executor: Any) -> str:
    """``changed_at`` once ``lib migrate`` has filled it, else ``updated_at``.

    *executor* is a Session or a Connection. One indexed lookup in the
    ``heavy_migrations`` table, so ``get_record_kinds`` and ``get_schema``
    can call it on every request.
    """
    try:
        exists = executor.execute(text(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'heavy_migrations'"
        )).first()
        if not exists:
            return EDIT_COLUMN
        done = executor.execute(
            text("SELECT 1 FROM heavy_migrations WHERE name = :n"), {"n": CURSOR_STEP}
        ).first()
    except Exception:  # noqa: BLE001 - a declaration must not break the tool
        return EDIT_COLUMN
    return CHANGE_COLUMN if done else EDIT_COLUMN


def cursor_columns(executor: Any) -> Dict[str, str]:
    """``{table: cursor column}`` for every record table."""
    column = cursor_column(executor)
    return {table: column for table in RECORD_TABLES}
