"""Open an existing library safely (audit 2026-12-17, book-B-B13).

``Library.open`` creates the directory, runs ``create_all`` and applies every
pending migration. Called on an arbitrary path, that silently turned any
directory into a library (``query stats ~/Downloads`` created ``library.db``,
``files/`` and ``covers/`` there), and a federation spawn of ``mcp-serve``
migrated the live library as a side effect.

Every command that is not meant to create a library goes through
:func:`open_existing`, which:

* refuses a path without ``library.db``, or whose ``library.db`` has no
  ``books`` table (:class:`NotALibraryError`); ``lib init`` and the import
  commands pass ``create=True``;
* reads the applied migrations (the probes only read, on a ``mode=rw``
  connection so that a hot journal left by a crash is rolled back as any
  open would; see :func:`_probe_connect`) and, when a
  migration is pending, first writes a SQLite backup-API snapshot of
  ``library.db`` to ``<library>/backups/`` after checking free disk space
  (:class:`InsufficientSpaceError` otherwise). Opening then applies the
  migrations as before, so the previous schema keeps working until it does.

Nothing here writes rows to ``library.db``; the only write SQLite may make
is rolling back a hot journal, which every read-write open does.
"""

from __future__ import annotations

import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import List

__all__ = [
    "NotALibraryError",
    "InsufficientSpaceError",
    "BACKUP_DIR_NAME",
    "pending_migrations",
    "snapshot_before_migrate",
    "ensure_library",
    "open_existing",
    "describe_snapshot",
]

#: Directory inside a library that holds pre-migration snapshots.
BACKUP_DIR_NAME = "backups"

# Head room on top of the database size before a snapshot is attempted.
_SPACE_MARGIN_BYTES = 64 * 1024 * 1024


class NotALibraryError(Exception):
    """The path is not an existing book-memex library."""


class InsufficientSpaceError(Exception):
    """Not enough free disk space for the pre-migration snapshot."""


def _probe_connect(db_path: Path) -> sqlite3.Connection:
    """Connection for the read-only probes below.

    ``mode=rw`` never creates a missing file, and the probes only read. It is
    not ``mode=ro`` because a read-only connection cannot roll back a hot
    journal: after any crash in the middle of a write (OOM, power loss, the
    federation killing a call on its timeout) SQLite answers every read with
    SQLITE_READONLY_ROLLBACK, and the library would look unreadable until
    something opened it read-write. Rolling the journal back is what any
    read-write open, ``Library.open`` included, does first anyway
    (book-B review B-R1).

    Path.as_uri() percent-encodes '#', '?' and '%', so the open stays on this
    file whatever the library path contains.
    """
    return sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=rw", uri=True)


def _tables(conn: sqlite3.Connection) -> set:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def pending_migrations(library_path: Path) -> List[str]:
    """Names of registered migrations that ``library.db`` has not recorded.

    Reads only. A database without ``schema_versions`` (a library older than
    migration tracking) reports every migration as pending.
    """
    from .db.migrations import MIGRATIONS

    db_path = Path(library_path) / "library.db"
    conn = _probe_connect(db_path)
    try:
        if "schema_versions" in _tables(conn):
            applied = {r[0] for r in conn.execute("SELECT migration_name FROM schema_versions")}
        else:
            applied = set()
    finally:
        conn.close()
    return [name for _version, name, _fn in MIGRATIONS if name not in applied]


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def snapshot_before_migrate(library_path: Path, *, reason: str = "pre-migrate") -> Path:
    """Write a backup-API snapshot of ``library.db`` into ``<library>/backups/``.

    Checks free space on the target filesystem first (database size plus a
    64 MiB margin) and raises :class:`InsufficientSpaceError` without writing
    anything when it is short. Returns the snapshot path.
    """
    from .exports.sqlite_snapshot import snapshot_sqlite

    library_path = Path(library_path)
    db_path = library_path / "library.db"
    backup_dir = library_path / BACKUP_DIR_NAME
    backup_dir.mkdir(exist_ok=True)

    need = db_path.stat().st_size + _SPACE_MARGIN_BYTES
    free = shutil.disk_usage(backup_dir).free
    if free < need:
        raise InsufficientSpaceError(
            f"a {reason} snapshot of library.db needs about {need // (1024 * 1024)} MiB "
            f"free in {backup_dir}, but only {free // (1024 * 1024)} MiB is free"
        )

    base = f"library.{reason}-{_stamp()}"
    dest = backup_dir / f"{base}.db"
    n = 2
    while dest.exists():
        dest = backup_dir / f"{base}-{n}.db"
        n += 1
    return snapshot_sqlite(db_path, dest)


def ensure_library(library_path: Path) -> Path:
    """Return the expanded path, or raise :class:`NotALibraryError`."""
    library_path = Path(library_path).expanduser()
    db_path = library_path / "library.db"
    if not db_path.is_file():
        raise NotALibraryError(
            f"not a book-memex library: {library_path} (no library.db). "
            "Create one with `book-memex lib init <path>`."
        )
    try:
        conn = _probe_connect(db_path)
        try:
            tables = _tables(conn)
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        raise NotALibraryError(
            f"not a book-memex library: {db_path} is not a readable SQLite database ({exc})"
        ) from None
    if "books" not in tables:
        raise NotALibraryError(
            f"not a book-memex library: {db_path} has no 'books' table"
        )
    return library_path


def open_existing(
    library_path: Path,
    *,
    create: bool = False,
    backup: bool = True,
    echo: bool = False,
    on_snapshot=None,
):
    """Open a library, refusing to create one unless ``create`` is set.

    For an existing library with pending migrations, a snapshot is written
    first (unless ``backup`` is false) and ``on_snapshot(path, pending)`` is
    called so the caller can tell the user. Returns the open ``Library``.
    """
    from .library_db import Library

    library_path = Path(library_path).expanduser()
    db_path = library_path / "library.db"
    if db_path.exists() or not create:
        ensure_library(library_path)
        pending = pending_migrations(library_path)
        if pending and backup:
            snap = snapshot_before_migrate(library_path)
            if on_snapshot is not None:
                on_snapshot(snap, pending)
    return Library.open(library_path, echo=echo)


def describe_snapshot(snapshot: Path, pending: List[str]) -> str:
    """One-line notice for a pre-migration snapshot."""
    names = ", ".join(pending[:4]) + (" ..." if len(pending) > 4 else "")
    return f"Schema migration pending ({names}); snapshot saved to {snapshot}"
