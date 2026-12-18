"""Open an existing library safely (audit 2026-12-17, book-B-B13).

``Library.open`` by default creates the directory, runs ``create_all`` and
applies every pending migration. Called on an arbitrary path, that silently
turned any directory into a library (``query stats ~/Downloads`` created
``library.db``, ``files/`` and ``covers/`` there), and a federation spawn of
``mcp-serve`` migrated the live library as a side effect. ``Library.open``
now takes ``create=`` and ``migrate=`` and enforces them itself, with the
checks below; the CLI, ``server.init_library`` and ``mcp.server.run_server``
all go through that one policy.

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
  ``mcp`` and ``serve`` pass ``migrate=False`` (or call
  :func:`refuse_if_pending`) and refuse a pending migration instead
  (:class:`MigrationPendingError`), naming ``book-memex lib migrate``.

Nothing here writes rows to ``library.db``; the only write SQLite may make
is rolling back a hot journal, which every read-write open does.
"""

from __future__ import annotations

import re
import shlex
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import List

__all__ = [
    "NotALibraryError",
    "InsufficientSpaceError",
    "MigrationPendingError",
    "BACKUP_DIR_NAME",
    "SPACE_MARGIN_BYTES",
    "pending_migrations",
    "snapshot_before_migrate",
    "ensure_library",
    "refuse_if_pending",
    "open_existing",
    "describe_snapshot",
    "show_path",
    "CREATE_COMMAND",
    "MIGRATE_COMMAND",
    "migrate_command",
]

#: Directory inside a library that holds pre-migration snapshots.
BACKUP_DIR_NAME = "backups"

#: Head room on top of the database size before a snapshot is attempted.
SPACE_MARGIN_BYTES = 64 * 1024 * 1024


class NotALibraryError(Exception):
    """The path is not an existing book-memex library."""


class InsufficientSpaceError(Exception):
    """Not enough free disk space for the pre-migration snapshot."""


class MigrationPendingError(Exception):
    """A schema migration is pending and this caller will not apply it.

    ``mcp`` and ``serve`` raise it instead of snapshotting and migrating:
    a snapshot of a multi-GB library takes minutes, far past the
    federation's 30 s startup budget, and every killed spawn used to leave
    another full-size partial copy behind (book-B review B-R2).
    """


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


def _remove_stale_partials(backup_dir: Path) -> None:
    """Delete ``library.*.db.partial`` copies (and their journals) that a
    killed snapshot left behind. They are never valid backups, and on a
    nearly full disk each one costs the size of the library."""
    for pattern in ("library.*.db.partial", "library.*.db.partial-journal"):
        for stale in backup_dir.glob(pattern):
            try:
                stale.unlink()
            except FileNotFoundError:
                pass


def snapshot_before_migrate(library_path: Path, *, reason: str = "pre-migrate") -> Path:
    """Write a backup-API snapshot of ``library.db`` into ``<library>/backups/``.

    Checks free space on the target filesystem first (database size plus a
    64 MiB margin) and raises :class:`InsufficientSpaceError` without writing
    anything when it is short. The copy is written under a ``.partial`` name
    and renamed when complete (:func:`snapshot_sqlite`), so an interrupted
    snapshot never looks like a usable backup; partials left by a killed
    earlier run are removed first. Returns the snapshot path.
    """
    from .exports.sqlite_snapshot import snapshot_sqlite

    library_path = Path(library_path)
    db_path = library_path / "library.db"
    backup_dir = library_path / BACKUP_DIR_NAME
    backup_dir.mkdir(exist_ok=True)

    _remove_stale_partials(backup_dir)
    need = db_path.stat().st_size + SPACE_MARGIN_BYTES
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


#: What a path must not hold to be shown as written: a C0 control (tab and
#: newline included), DEL, a C1 control, or a bidi embedding, override or
#: isolate (closure D15). Narrower than ``str.isprintable``, which also
#: refuses the no-break and ideographic spaces, ZWJ and unassigned code
#: points, all ordinary in file names (D15 review F2).
_UNSHOWABLE = re.compile("[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def show_path(path: Path) -> str:
    """A path for a one-line message: as written, or ``repr`` when it holds
    a terminal control or a bidi control (:data:`_UNSHOWABLE`), so the
    message stays on one line and cannot drive the terminal (closure
    D12/D13/D15)."""
    text = str(path)
    if _UNSHOWABLE.search(text):
        return repr(text)
    return text


#: The command that creates a library, with a literal placeholder: messages
#: never paste a user's path or id into a suggested command (closure D13).
CREATE_COMMAND = "book-memex lib init <path>"


def ensure_library(library_path: Path) -> Path:
    """Return the expanded path, or raise :class:`NotALibraryError`.

    Only reads: a missing directory (or a missing parent) is reported, never
    created. Each message is one line naming the path, and the ones for a
    missing library name :data:`CREATE_COMMAND`.
    """
    library_path = Path(library_path).expanduser()
    db_path = library_path / "library.db"
    if not db_path.is_file():
        where = "no such directory" if not library_path.is_dir() else "no library.db"
        raise NotALibraryError(
            f"not a book-memex library: {show_path(library_path)} ({where}). "
            f"Create one with `{CREATE_COMMAND}`."
        )
    try:
        conn = _probe_connect(db_path)
        try:
            tables = _tables(conn)
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        raise NotALibraryError(
            f"not a book-memex library: {show_path(db_path)} is not a readable "
            f"SQLite database ({exc})"
        ) from None
    if "books" not in tables:
        raise NotALibraryError(
            f"not a book-memex library: {show_path(db_path)} has no 'books' table"
        )
    return library_path


#: The migrate command for a path that cannot be shown on one line.
MIGRATE_COMMAND = "book-memex lib migrate <library>"


def migrate_command(library_path: Path) -> str:
    """``book-memex lib migrate <path>`` with the path shell-quoted, so it
    pastes back as exactly that path; :data:`MIGRATE_COMMAND` (a literal
    placeholder) when the path holds a control character, since a quoted
    newline would still split the message across lines (closure review F3).
    """
    text = str(library_path)
    if show_path(library_path) != text:
        return MIGRATE_COMMAND
    return f"book-memex lib migrate {shlex.quote(text)}"


def refuse_if_pending(library_path: Path) -> None:
    """Raise :class:`MigrationPendingError` when a migration is pending.

    The message is one line naming the command that applies it (with its
    snapshot): see :func:`migrate_command`.
    """
    library_path = Path(library_path).expanduser()
    pending = pending_migrations(library_path)
    if pending:
        names = ", ".join(pending[:4]) + (" ..." if len(pending) > 4 else "")
        raise MigrationPendingError(
            f"schema migration pending in {show_path(library_path)} ({names}). Run "
            f"`{migrate_command(library_path)}` first; it snapshots library.db "
            "to backups/ and then applies the migration."
        )


def open_existing(
    library_path: Path,
    *,
    create: bool = False,
    backup: bool = True,
    echo: bool = False,
    on_snapshot=None,
    migrate: bool = True,
):
    """Open a library, refusing to create one unless ``create`` is set.

    For an existing library with pending migrations, a snapshot is written
    first (unless ``backup`` is false) and ``on_snapshot(path, pending)`` is
    called so the caller can tell the user. With ``migrate=False`` (the
    long-running servers) a pending migration raises
    :class:`MigrationPendingError` instead, before anything is written.
    Returns the open ``Library``.
    """
    from .library_db import Library

    library_path = Path(library_path).expanduser()
    db_path = library_path / "library.db"
    if db_path.exists():
        # Even with create=True an existing library.db must be a library:
        # never add tables to (or snapshot) somebody else's SQLite file.
        ensure_library(library_path)
        if migrate and backup:
            pending = pending_migrations(library_path)
            if pending:
                snap = snapshot_before_migrate(library_path)
                if on_snapshot is not None:
                    on_snapshot(snap, pending)
    # Library.open applies the create/migrate policy itself (one policy for
    # the CLI, the REST server and the MCP server).
    return Library.open(library_path, echo=echo, create=create, migrate=migrate)


def describe_snapshot(snapshot: Path, pending: List[str]) -> str:
    """One-line notice for a pre-migration snapshot."""
    names = ", ".join(pending[:4]) + (" ..." if len(pending) > 4 else "")
    return f"Schema migration pending ({names}); snapshot saved to {show_path(snapshot)}"
