"""Cheap additive schema steps that run on every open.

The migration rule (memex audit 2026-12-17, R5) allows opening a database to
add nullable columns and create indexes, nothing heavier. Each step here is
idempotent (it checks the live schema first) and leaves the previous code
working: the new columns are nullable and older code never reads them.
Heavy steps (FTS rebuilds, backfills) live in ``db.heavy_migrations`` and run
only through ``book-memex lib migrate``.

New tables need nothing here: ``Base.metadata.create_all`` creates missing
tables on open (``tombstones``, ``book_aliases``).
"""

from __future__ import annotations

import logging
from typing import Dict, List, Tuple

from sqlalchemy import text
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)

#: (table, column, DDL type). Every column is nullable with no default, so
#: ``ALTER TABLE ... ADD COLUMN`` is O(1) in SQLite (no table rewrite).
ADDITIVE_COLUMNS: List[Tuple[str, str, str]] = [
    # Change cursor for reading sessions (memex contract C16). Existing rows
    # stay NULL until `lib migrate` backfills them; readers fall back to
    # end_time/start_time meanwhile.
    ("reading_sessions", "updated_at", "DATETIME"),
    # URIs of books a note was attached to that were later hard-deleted
    # (JSON array). The link rows themselves cascade away with the book; the
    # note keeps naming its book here, and re-importing that book re-links
    # it (audit book-A-B15, convention C9).
    ("marginalia", "orphan_book_uris", "JSON"),
    # Per-file segment-index state (services.content_indexer): which
    # extractor version indexed the file and with what outcome, so
    # the content repair (services.content_repair) can resume and skip
    # current files.
    ("files", "content_index_version", "VARCHAR(50)"),
    ("files", "content_index_status", "VARCHAR(20)"),
    # When this archive last wrote the row, the C16 change cursor once
    # `lib migrate` has filled it (db.change_cursor; review F2). updated_at
    # stays the edit time, which an arkiv import sets to the bundle's.
    ("books", "changed_at", "DATETIME"),
    ("marginalia", "changed_at", "DATETIME"),
    ("reading_sessions", "changed_at", "DATETIME"),
]

#: (index name, table, column list). CREATE INDEX IF NOT EXISTS is cheap on
#: tables this size and never changes data.
ADDITIVE_INDEXES: List[Tuple[str, str, str]] = [
    ("idx_book_updated", "books", "updated_at"),
    ("idx_marginalia_updated", "marginalia", "updated_at"),
    ("idx_reading_session_updated", "reading_sessions", "updated_at"),
    ("idx_book_changed", "books", "changed_at"),
    ("idx_marginalia_changed", "marginalia", "changed_at"),
    ("idx_reading_session_changed", "reading_sessions", "changed_at"),
    ("idx_book_archived", "books", "archived_at"),
    ("idx_file_book", "files", "book_id"),
    ("idx_reading_session_book", "reading_sessions", "book_id"),
    ("idx_cover_book", "covers", "book_id"),
]


def _columns(conn, table: str) -> Dict[str, str]:
    return {row[1]: row[2] for row in conn.execute(text(f'PRAGMA table_info("{table}")'))}


def ensure_additive_schema(engine: Engine) -> List[str]:
    """Add the missing columns and indexes; return what was added."""
    added: List[str] = []
    with engine.begin() as conn:
        tables = {
            r[0] for r in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table'")
            )
        }
        for table, column, ddl in ADDITIVE_COLUMNS:
            if table not in tables:
                continue
            if column not in _columns(conn, table):
                conn.execute(text(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {ddl}'))
                added.append(f"{table}.{column}")
        for name, table, cols in ADDITIVE_INDEXES:
            if table not in tables:
                continue
            col_names = [c.strip() for c in cols.split(",")]
            if not all(c in _columns(conn, table) for c in col_names):
                continue
            exists = conn.execute(
                text("SELECT 1 FROM sqlite_master WHERE type='index' AND name=:n"),
                {"n": name},
            ).fetchone()
            if not exists:
                conn.execute(text(f'CREATE INDEX IF NOT EXISTS "{name}" ON "{table}" ({cols})'))
                added.append(name)
    if added:
        logger.debug("additive schema steps applied: %s", ", ".join(added))
    return added
