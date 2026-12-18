"""Consistent SQLite snapshots through the backup API.

A plain file copy of ``library.db`` can tear while ``serve`` or ``mcp-serve``
is writing (rollback-journal mode rewrites pages in place), and it misses a hot
journal. ``sqlite3.Connection.backup`` copies a transactionally consistent image
instead. Every code path that ships a copy of the library database (``lib
backup``, ``export echo``) goes through :func:`snapshot_sqlite`.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

__all__ = ["snapshot_sqlite", "integrity_ok"]


def snapshot_sqlite(src: Path, dest: Path, *, timeout: float = 30.0) -> Path:
    """Write a consistent copy of the SQLite database ``src`` to ``dest``.

    ``dest`` must not exist. The copy uses ``journal_mode=DELETE`` so it is a
    single self-contained file with no ``-wal``/``-shm`` sidecars.

    The copy is written to ``<dest>.partial`` and renamed to ``dest`` only
    when it is complete, so ``dest`` never names a half-written file. On any
    failure, including ``KeyboardInterrupt``, the partial file and its journal
    are removed. A process killed outright (SIGKILL) can still leave a
    ``.partial`` file, which no reader mistakes for a snapshot (book-B
    review B-R2).
    """
    src = Path(src)
    dest = Path(dest)
    if not src.is_file():
        raise FileNotFoundError(f"database not found: {src}")
    if dest.exists():
        raise FileExistsError(f"snapshot target already exists: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_name(dest.name + ".partial")
    leftovers = (partial, partial.with_name(partial.name + "-journal"))
    for stale in leftovers:
        stale.unlink(missing_ok=True)

    try:
        source = sqlite3.connect(str(src), timeout=timeout)
        try:
            target = sqlite3.connect(str(partial))
            try:
                source.backup(target)
                target.execute("PRAGMA journal_mode=DELETE")
            finally:
                target.close()
        finally:
            source.close()
        if dest.exists():
            raise FileExistsError(f"snapshot target already exists: {dest}")
        os.replace(partial, dest)
    except BaseException:
        for stale in leftovers:
            stale.unlink(missing_ok=True)
        raise
    return dest


def integrity_ok(db_path: Path) -> tuple[bool, str]:
    """Return ``(ok, detail)`` for ``PRAGMA integrity_check`` on ``db_path``.

    The database is opened read-only, so a corrupt or foreign file is never
    modified by the check.
    """
    db_path = Path(db_path)
    if not db_path.is_file():
        return False, "library.db is missing"
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        return False, f"not a readable SQLite database ({exc})"
    if [r[0] for r in rows] != ["ok"]:
        return False, "integrity_check failed: " + "; ".join(str(r[0]) for r in rows[:5])
    if "books" not in tables:
        return False, "database has no 'books' table (not a book-memex library)"
    return True, "ok"
