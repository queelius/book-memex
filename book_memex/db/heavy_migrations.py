"""Heavy schema steps that run only through ``book-memex lib migrate``.

The migration rule (memex audit 2026-12-17, R5): rebuilding an FTS index,
backfilling a column or changing the journal mode never happens as a side
effect of opening a library (the federation spawns ``mcp-serve`` on the live
3.8 GB library). These steps run from :func:`run_heavy_migrations`, which
``db.migrations.run_all_migrations`` (the body of ``lib migrate``) calls. It
first checks free disk space and writes a SQLite backup-API snapshot of
``library.db`` to ``<library>/backups/``. Every code path keeps working on
the schema from before these steps:

* content search builds snippets in Python until ``book_content_fts`` has
  the new column names (``services.content_search.fts_has_content_column``);
* ``books_fts`` is still written explicitly by every code path that changes a
  title or description, so the triggers only remove drift;
* readers fall back to ``end_time``/``start_time``/``created_at`` while
  ``updated_at`` is NULL.

A brand-new library has nothing to convert, so ``db.session.prepare_schema``
applies every step at creation (:func:`apply_on_fresh_library`).

Applied steps are recorded in their own table, ``heavy_migrations`` (name,
applied_at in the memex C17 form), so the registered-migration guard
(``schema_versions``) that makes ``mcp`` and ``serve`` refuse to start is not
triggered by them.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from ..open_guard import (  # noqa: F401 (re-exported)
    BACKUP_DIR_NAME,
    SPACE_MARGIN_BYTES,
    InsufficientSpaceError,
    snapshot_before_migrate,
)
from .change_cursor import CURSOR_STEP

logger = logging.getLogger(__name__)

TABLE = "heavy_migrations"

# SPACE_MARGIN_BYTES (head room on top of the database size), BACKUP_DIR_NAME
# and InsufficientSpaceError are the open guard's, so the CLI's
# pre-migration snapshot and this one are one implementation and one error.


@dataclass(frozen=True)
class HeavyStep:
    name: str
    description: str
    apply: Callable[[Connection], None]


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------

BOOK_CONTENT_FTS_DDL = """
    CREATE VIRTUAL TABLE book_content_fts USING fts5(
        content,
        title,
        content='book_content',
        content_rowid='id',
        tokenize='porter unicode61'
    )
"""

BOOK_CONTENT_TRIGGERS = (
    """
    CREATE TRIGGER book_content_ai AFTER INSERT ON book_content BEGIN
        INSERT INTO book_content_fts (rowid, content, title)
        VALUES (new.id, new.content, new.title);
    END
    """,
    """
    CREATE TRIGGER book_content_au AFTER UPDATE ON book_content BEGIN
        INSERT INTO book_content_fts (book_content_fts, rowid, content, title)
        VALUES ('delete', old.id, old.content, old.title);
        INSERT INTO book_content_fts (rowid, content, title)
        VALUES (new.id, new.content, new.title);
    END
    """,
    """
    CREATE TRIGGER book_content_ad AFTER DELETE ON book_content BEGIN
        INSERT INTO book_content_fts (book_content_fts, rowid, content, title)
        VALUES ('delete', old.id, old.content, old.title);
    END
    """,
)


def _rebuild_book_content_fts(conn: Connection) -> None:
    """Recreate ``book_content_fts`` with columns that exist in
    ``book_content`` and rebuild it (audit book-A-B5).

    Migration 12 declared ``text, title, book_id, content_id`` over a content
    table that has ``content`` and no ``book_id``/``content_id``, so FTS5
    could never read a row back: ``snippet()``, ``highlight()`` and the
    ``'rebuild'`` command all failed. The triggers pass the content row's
    values verbatim (NULL title included) so ``'delete'`` always matches
    what ``'rebuild'`` indexed.
    """
    tables = {r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))}
    if "book_content" not in tables:
        return
    for trig in ("book_content_ai", "book_content_au", "book_content_ad"):
        conn.execute(text(f"DROP TRIGGER IF EXISTS {trig}"))
    conn.execute(text("DROP TABLE IF EXISTS book_content_fts"))
    conn.execute(text(BOOK_CONTENT_FTS_DDL))
    for ddl in BOOK_CONTENT_TRIGGERS:
        conn.execute(text(ddl))
    conn.execute(text("INSERT INTO book_content_fts (book_content_fts) VALUES ('rebuild')"))


BOOKS_FTS_TRIGGERS = (
    """
    CREATE TRIGGER IF NOT EXISTS books_fts_book_ai AFTER INSERT ON books BEGIN
        INSERT INTO books_fts (book_id, title, description, extracted_text)
        VALUES (new.id, new.title, COALESCE(new.description, ''), '');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS books_fts_book_au AFTER UPDATE OF title, description ON books
    WHEN old.title IS NOT new.title OR old.description IS NOT new.description BEGIN
        UPDATE books_fts SET title = new.title, description = COALESCE(new.description, '')
        WHERE book_id = new.id;
        INSERT INTO books_fts (book_id, title, description, extracted_text)
        SELECT new.id, new.title, COALESCE(new.description, ''), ''
        WHERE NOT EXISTS (SELECT 1 FROM books_fts WHERE book_id = new.id);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS books_fts_book_ad AFTER DELETE ON books BEGIN
        DELETE FROM books_fts WHERE book_id = old.id;
    END
    """,
)


def _books_fts_triggers(conn: Connection) -> None:
    """Maintain ``books_fts`` title/description by trigger and repair drift
    (audit book-A-B11).

    Before this, ``books_fts`` was written by hand in four places and missed
    in two (arkiv import, merge): 77 books of the live library had no row and
    could not be found by any word of their title. This step removes rows of
    books that no longer exist, keeps one row per book, adds a row
    (metadata only) for every book without one, and installs the triggers.
    The explicit writers stay; they are idempotent (delete, then insert).
    """
    tables = {r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))}
    if "books_fts" not in tables:
        return
    conn.execute(text("DELETE FROM books_fts WHERE book_id NOT IN (SELECT id FROM books)"))
    conn.execute(text(
        "DELETE FROM books_fts WHERE rowid NOT IN "
        "(SELECT max(rowid) FROM books_fts GROUP BY book_id)"
    ))
    conn.execute(text(
        "INSERT INTO books_fts (book_id, title, description, extracted_text) "
        "SELECT b.id, b.title, COALESCE(b.description, ''), '' FROM books b "
        "WHERE b.id NOT IN (SELECT book_id FROM books_fts)"
    ))
    for ddl in BOOKS_FTS_TRIGGERS:
        conn.execute(text(ddl))


def _backfill_updated_at(conn: Connection) -> None:
    """Fill the change-cursor columns that are NULL (memex contract C16).

    ``reading_sessions.updated_at`` is new (added on open, NULL for existing
    rows): it takes the session's end time, else its start time. Notes made
    before ``marginalia.updated_at`` had a default take their creation time.
    """
    cols = {r[1] for r in conn.execute(text("PRAGMA table_info(reading_sessions)"))}
    if "updated_at" in cols:
        conn.execute(text(
            "UPDATE reading_sessions SET updated_at = COALESCE(end_time, start_time) "
            "WHERE updated_at IS NULL"
        ))
    conn.execute(text(
        "UPDATE marginalia SET updated_at = created_at WHERE updated_at IS NULL"
    ))


def _backfill_changed_at(conn: Connection) -> None:
    """Stamp ``changed_at`` on every record row with the migrate time.

    Every row, not only the NULL ones: a sync then re-reads each record
    once, which also picks up what the old cursor (``updated_at``, which an
    arkiv merge sets to a past time) had missed. Once this step is recorded
    ``get_record_kinds`` declares ``changed_at`` (db.change_cursor).
    """
    from .change_cursor import CHANGE_COLUMN, RECORD_TABLES
    from .models import utc_now

    stamp = utc_now().strftime("%Y-%m-%d %H:%M:%S.%f")
    for table in RECORD_TABLES:
        cols = {r[1] for r in conn.execute(text(f'PRAGMA table_info("{table}")'))}
        if not cols:
            continue
        if CHANGE_COLUMN not in cols:
            conn.execute(text(f'ALTER TABLE "{table}" ADD COLUMN {CHANGE_COLUMN} DATETIME'))
        conn.execute(text(f'UPDATE "{table}" SET {CHANGE_COLUMN} = :t'), {"t": stamp})


#: The knowledge-graph prototype's tables, children first. Nothing in
#: book-memex ever wrote them (audit book-B D3; graphs belong to the
#: federation), and the ORM models are gone, so ``lib migrate`` drops them.
RETIRED_CONCEPT_TABLES = ("concept_relations", "book_concepts", "concepts")


class RetiredTablesNotEmptyError(RuntimeError):
    """A retired table holds rows, so ``lib migrate`` will not drop it."""


def _drop_concept_tables(conn: Connection) -> None:
    """Drop the unused ``concepts`` / ``book_concepts`` / ``concept_relations``.

    Emptiness is asserted first, for all three together: if any holds a row
    (book-memex never wrote one, so it came from elsewhere), nothing is
    dropped and the step fails with the row counts, leaving the earlier
    steps applied and this one pending. ``lib migrate`` has already written
    its snapshot of ``library.db`` before any heavy step runs.
    """
    present = [
        t for t in RETIRED_CONCEPT_TABLES
        if conn.execute(
            text("SELECT 1 FROM sqlite_master WHERE type='table' AND name=:t"), {"t": t}
        ).fetchone()
    ]
    counts = {t: conn.execute(text(f'SELECT COUNT(*) FROM "{t}"')).scalar() for t in present}
    nonempty = {t: n for t, n in counts.items() if n}
    if nonempty:
        listed = ", ".join(f"{t}: {n}" for t, n in nonempty.items())
        raise RetiredTablesNotEmptyError(
            f"the retired concept tables hold rows ({listed}); nothing was dropped. "
            "book-memex never writes them, so copy the rows out if you need them, "
            "delete them, and run `book-memex lib migrate <library>` again."
        )
    for table in present:
        conn.execute(text(f'DROP TABLE "{table}"'))


HEAVY_STEPS: List[HeavyStep] = [
    HeavyStep(
        "book_content_fts_columns",
        "Recreate book_content_fts as (content, title) over book_content and rebuild it",
        _rebuild_book_content_fts,
    ),
    HeavyStep(
        "books_fts_triggers",
        "Maintain books_fts by trigger; drop ghost rows; index books without a row",
        _books_fts_triggers,
    ),
    HeavyStep(
        "backfill_updated_at",
        "Backfill reading_sessions.updated_at and NULL marginalia.updated_at",
        _backfill_updated_at,
    ),
    HeavyStep(
        CURSOR_STEP,
        "Stamp changed_at on every book, note and reading session; then declare it "
        "as the change cursor",
        _backfill_changed_at,
    ),
    HeavyStep(
        "drop_concept_tables",
        "Drop the unused concepts, book_concepts and concept_relations tables "
        "(only when all three are empty)",
        _drop_concept_tables,
    ),
]


# ---------------------------------------------------------------------------
# Bookkeeping
# ---------------------------------------------------------------------------

def _utc_stamp() -> str:
    from .models import utc_stamp
    return utc_stamp()


def _ensure_table(conn: Connection) -> None:
    conn.execute(text(
        f"CREATE TABLE IF NOT EXISTS {TABLE} ("
        "name VARCHAR(100) NOT NULL PRIMARY KEY, applied_at VARCHAR(27) NOT NULL)"
    ))


def applied_steps(engine: Engine) -> List[str]:
    with engine.connect() as conn:
        exists = conn.execute(
            text("SELECT 1 FROM sqlite_master WHERE type='table' AND name=:t"), {"t": TABLE}
        ).fetchone()
        if not exists:
            return []
        return [r[0] for r in conn.execute(text(f"SELECT name FROM {TABLE}"))]


def pending_steps(engine: Engine) -> List[HeavyStep]:
    done = set(applied_steps(engine))
    return [s for s in HEAVY_STEPS if s.name not in done]


def _apply(engine: Engine, step: HeavyStep) -> None:
    with engine.begin() as conn:
        _ensure_table(conn)
        step.apply(conn)
        conn.execute(
            text(f"INSERT OR REPLACE INTO {TABLE} (name, applied_at) VALUES (:n, :t)"),
            {"n": step.name, "t": _utc_stamp()},
        )
    logger.info("heavy migration applied: %s", step.name)


def apply_on_fresh_library(engine: Engine) -> None:
    """Apply every step to a library created just now (nothing to convert)."""
    for step in pending_steps(engine):
        _apply(engine, step)


def snapshot_before_heavy(library_path: Path, *, reason: str = "pre-migrate") -> Path:
    """Backup-API snapshot of ``library.db`` into ``<library>/backups/``.

    The open guard's :func:`~book_memex.open_guard.snapshot_before_migrate`:
    a free-space check first (database size plus a 64 MiB margin;
    :class:`InsufficientSpaceError` without writing when it is short),
    stale ``.partial`` copies removed, and the copy renamed into place only
    when complete.
    """
    return snapshot_before_migrate(library_path, reason=reason)


def run_heavy_migrations(
    library_path: Path,
    *,
    dry_run: bool = False,
    snapshot: bool = True,
    on_snapshot: Optional[Callable[[Path], None]] = None,
) -> Dict[str, bool]:
    """Apply the pending heavy steps; return ``{name: applied}`` for all.

    With ``dry_run`` nothing is written and pending steps report ``True``.
    Otherwise, when a step is pending and ``snapshot`` is true, a snapshot is
    written first (:func:`snapshot_before_heavy`) and passed to
    ``on_snapshot``. Each step runs in its own transaction and is recorded
    when it commits, so an interrupted run resumes at the failed step.
    """
    from .session import make_engine

    library_path = Path(library_path)
    engine = make_engine(library_path / "library.db")
    try:
        done = set(applied_steps(engine))
        results = {s.name: False for s in HEAVY_STEPS if s.name in done}
        pending = [s for s in HEAVY_STEPS if s.name not in done]
        if dry_run:
            results.update({s.name: True for s in pending})
            return results
        if pending and snapshot:
            snap = snapshot_before_heavy(library_path)
            logger.info("snapshot before heavy migrations: %s", snap)
            if on_snapshot is not None:
                on_snapshot(snap)
        for step in pending:
            _apply(engine, step)
            results[step.name] = True
        return results
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# Journal mode (opt-in, not a registered step)
# ---------------------------------------------------------------------------

def set_journal_mode(library_path: Path, mode: str) -> str:
    """Switch ``library.db`` to ``wal`` or back to ``delete``; return the mode
    SQLite reports afterwards.

    WAL lets readers and a writer work at once and, with
    ``synchronous=NORMAL`` (set per connection in WAL mode by
    ``db.session``), cuts an fsync per commit. It is persistent and leaves
    ``-wal``/``-shm`` files beside the database while it is open, so a plain
    file copy of ``library.db`` alone can miss committed data: every copy
    this package makes goes through the SQLite backup API. It is not switched
    on by any migration; call this deliberately, with no other process
    holding the library open.
    """
    import sqlite3

    mode = mode.lower()
    if mode not in ("wal", "delete"):
        raise ValueError("mode must be 'wal' or 'delete'")
    db_path = Path(library_path) / "library.db"
    if not db_path.is_file():
        raise FileNotFoundError(db_path)
    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        got = conn.execute(f"PRAGMA journal_mode={mode}").fetchone()[0]
    finally:
        conn.close()
    return str(got).lower()
