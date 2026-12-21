"""
Database session management for book-memex.

Each open library has its own engine and its own thread-local session
registry (:class:`LibraryDatabase`). Before 2026-12 one module-global engine
and registry served every ``Library`` in the process, so opening a second
library and closing the first disposed the second's engine and discarded its
uncommitted work (audit 2026-12-17, book-A-B13).

The module-level functions (:func:`init_db`, :func:`get_session`,
:func:`get_scoped_session`, :func:`close_db`, :func:`session_scope`) keep
working: they act on the *current* database, the one most recently opened
through them or through ``Library.open``. The web server's per-request
session release uses :func:`get_scoped_session` this way.
"""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine, URL
from sqlalchemy.orm import Session, scoped_session, sessionmaker

from .models import Base

logger = logging.getLogger(__name__)

#: How long a connection waits for another writer's lock before failing with
#: "database is locked". SQLite's Python default is 5 s, which an import that
#: holds the write lock through extraction exceeded (book-A-B14).
BUSY_TIMEOUT_MS = 30_000


def sqlite_url(db_path: Path) -> URL:
    """SQLAlchemy URL for a SQLite file, safe for any path.

    An f-string ``sqlite:///{path}`` is parsed as a URL, so a library path
    containing ``?`` or ``#`` loses everything after that character (the
    database lands in the wrong directory under the wrong name).
    ``URL.create`` keeps the path verbatim.
    """
    return URL.create('sqlite', database=str(db_path))


def _on_connect(dbapi_conn, connection_record) -> None:
    """Per-connection settings.

    * ``foreign_keys=ON``: SQLite leaves FK enforcement off by default.
    * ``busy_timeout``: wait up to :data:`BUSY_TIMEOUT_MS` for a lock.
    * ``synchronous=NORMAL`` only in WAL mode, where it is durable against
      application crashes and loses at most the last commits on power loss.
      In rollback-journal mode the default (FULL) stays: NORMAL there can
      corrupt the database on power loss. WAL itself is switched on only by
      the explicit ``lib migrate`` step (``db.heavy_migrations``), never on
      open.
    """
    cursor = dbapi_conn.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        cursor.execute("PRAGMA cache_size=-64000")
        cursor.execute("PRAGMA temp_store=MEMORY")
        cursor.execute("PRAGMA mmap_size=268435456")
        row = cursor.execute("PRAGMA journal_mode").fetchone()
        if row and str(row[0]).lower() == "wal":
            cursor.execute("PRAGMA synchronous=NORMAL")
    finally:
        cursor.close()


def _begin_before_savepoint(conn, name) -> None:
    """Open the transaction before a SAVEPOINT that would otherwise start it.

    The stdlib driver emits ``BEGIN`` only before DML. A ``SAVEPOINT`` issued
    first therefore starts the transaction itself, and its ``RELEASE``
    commits everything, so a later ``session.rollback()`` undoes nothing.
    Emitting ``BEGIN`` here when no transaction is open keeps the savepoint
    nested inside a real transaction (Wave 1 follow-up to book-A-B1).
    """
    dbapi_conn = conn.connection.dbapi_connection
    if dbapi_conn is not None and not dbapi_conn.in_transaction:
        dbapi_conn.execute("BEGIN")


def make_engine(db_path: Path, echo: bool = False) -> Engine:
    """An engine for ``db_path`` with the connection settings above."""
    engine = create_engine(sqlite_url(Path(db_path)), echo=echo)
    event.listen(engine, "connect", _on_connect)
    event.listen(engine, "savepoint", _begin_before_savepoint)
    return engine


def _create_books_fts(engine: Engine) -> None:
    with engine.begin() as conn:
        exists = conn.execute(
            text("SELECT 1 FROM sqlite_master WHERE type='table' AND name='books_fts'")
        ).fetchone()
        if not exists:
            conn.execute(text("""
                CREATE VIRTUAL TABLE books_fts USING fts5(
                    book_id UNINDEXED,
                    title,
                    description,
                    extracted_text,
                    tokenize='porter unicode61'
                )
            """))


def _is_empty_database(engine: Engine) -> bool:
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT count(*) FROM sqlite_master WHERE type='table'")
        ).scalar() == 0


def prepare_schema(engine: Engine, library_path: Path) -> None:
    """Bring ``library.db`` to the schema this code reads and writes.

    Runs on every open. On an existing library it does only what the
    migration rule allows on open: create missing tables, apply the cheap
    additive steps (:func:`book_memex.db.additive.ensure_additive_schema`:
    ADD COLUMN, CREATE INDEX IF NOT EXISTS) and the registered migrations
    (``db.migrations.MIGRATIONS``; the CLI snapshots before applying a
    pending one and ``mcp``/``serve`` refuse to start). The heavy steps in
    ``db.heavy_migrations`` (FTS rebuilds, backfills, journal mode) run only
    through ``run_all_migrations``, which ``book-memex lib migrate`` calls
    after a snapshot. A brand-new library has nothing to convert, so they
    are applied at creation.
    """
    fresh = _is_empty_database(engine)

    # Create all tables (a no-op for tables that exist).
    Base.metadata.create_all(engine)
    _create_books_fts(engine)

    from .additive import ensure_additive_schema
    ensure_additive_schema(engine)

    from .migrations import run_registered_migrations
    run_registered_migrations(library_path)

    if fresh:
        from .heavy_migrations import apply_on_fresh_library
        apply_on_fresh_library(engine)


class LibraryDatabase:
    """One library's engine plus its thread-local session registry.

    The registry is a ``scoped_session``: the FastAPI server shares one
    ``Library`` across worker threads, and each thread resolves to its own
    ``Session`` through the proxy, so concurrent requests never share
    uncommitted state. Single-threaded callers (CLI, MCP) see one session.
    """

    def __init__(self, library_path: Path, engine: Engine, registry: scoped_session):
        self.library_path = Path(library_path)
        self.engine = engine
        self.registry = registry
        self.closed = False

    def dispose(self) -> None:
        """Release every thread's session, then the engine's connections."""
        if self.closed:
            return
        self.closed = True
        self.registry.remove()
        self.engine.dispose()


def open_database(library_path: Path, echo: bool = False) -> LibraryDatabase:
    """Open (creating if needed) ``<library_path>/library.db``."""
    library_path = Path(library_path)
    library_path.mkdir(parents=True, exist_ok=True)
    engine = make_engine(library_path / 'library.db', echo=echo)
    try:
        prepare_schema(engine, library_path)
    except BaseException:
        engine.dispose()
        raise
    registry = scoped_session(sessionmaker(bind=engine))
    return LibraryDatabase(library_path, engine, registry)


# The "current" database for the module-level helpers below.
_lock = threading.Lock()
_current: Optional[LibraryDatabase] = None


def set_current(db: Optional[LibraryDatabase]) -> None:
    """Make ``db`` the database the module-level helpers act on."""
    global _current
    with _lock:
        _current = db


def release_current(db: LibraryDatabase) -> None:
    """Forget ``db`` as the current database if it is (on close)."""
    global _current
    with _lock:
        if _current is db:
            _current = None


def current_database() -> Optional[LibraryDatabase]:
    return _current


def init_db(library_path: Path, echo: bool = False) -> Engine:
    """Open a library database, make it current, and return its engine.

    Kept for callers that use the module-level session helpers;
    ``Library.open`` uses :func:`open_database` directly.
    """
    db = open_database(Path(library_path), echo=echo)
    set_current(db)
    return db.engine


def _require_current() -> LibraryDatabase:
    db = _current
    if db is None or db.closed:
        raise RuntimeError("Database not initialized. Call init_db() first.")
    return db


def get_session() -> Session:
    """The calling thread's session on the current database."""
    return _require_current().registry()


def get_scoped_session() -> scoped_session:
    """The current database's thread-local session registry (the proxy).

    Holding the registry rather than a resolved ``Session`` lets a
    long-lived object be shared across threads: every attribute access on
    the proxy is dispatched to the calling thread's own ``Session``.
    """
    return _require_current().registry


@contextmanager
def session_scope():
    """A transactional scope on the current database.

    Usage:
        with session_scope() as session:
            session.add(book)
            # Automatically commits or rolls back
    """
    session = get_session()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def close_db() -> None:
    """Dispose the current database (its sessions and connections)."""
    global _current
    with _lock:
        db, _current = _current, None
    if db is not None:
        db.dispose()


def get_or_create(session: Session, model, **kwargs):
    """
    Get existing instance or create new one.

    Args:
        session: Database session
        model: SQLAlchemy model class
        **kwargs: Filter criteria and/or values to set

    Returns:
        Tuple of (instance, created: bool)
    """
    instance = session.query(model).filter_by(**kwargs).first()
    if instance:
        return instance, False
    else:
        instance = model(**kwargs)
        session.add(instance)
        return instance, True
