"""Read-only SQL for the MCP ``execute_sql`` tool and the ``query sql`` CLI.

Both run through the shared bounded runner ``arkiv.kit.sql.run_readonly``
(memex contract C12): a separate ``mode=ro`` connection built from
``Path.as_uri()``, ``PRAGMA query_only``, a statement gate (``SELECT``,
``WITH``, ``VALUES`` or a read ``PRAGMA``, optionally under ``EXPLAIN``),
an allowlist authorizer (reads, functions, recursive CTEs and read pragmas,
so FTS5 tables open), one statement per call, and bounds on rows, bytes and
wall-clock time.

- :func:`run_sql` returns the C12 envelope for the MCP tool:
  ``{columns, rows: [{col: value}], row_count, truncated, reason}``, and
  raises :class:`arkiv.kit.sql.ReadOnlyQueryError` (a ``ValueError``) on any
  failure, so MCP reports ``isError``.
- :class:`ReadOnlySQLExecutor` keeps the older shape for the CLI
  (``rows`` as lists, ``truncated`` only when true, ``{"error": msg}`` on
  failure). The CLI is the library owner's own trusted caller: it gets the
  row cap it asks for, but no byte cap or deadline.

No write path exists. ``PRAGMA database_list`` is refused here (decision
D3 of the 2026-12 audit: it returns the host path of the library) until the
shared helper drops it from its allowlist.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Union

from arkiv.kit.sql import (
    DEFAULT_DEADLINE_S,
    DEFAULT_LIMIT,
    DEFAULT_MAX_BYTES,
    MAX_LIMIT,
    ReadOnlyQueryError,
    readonly_authorizer,
    run_readonly,
)

__all__ = [
    "DEFAULT_MAX_ROWS",
    "ReadOnlyQueryError",
    "ReadOnlySQLExecutor",
    "SqlBounds",
    "readonly_uri",
    "run_sql",
]

#: Row cap of the CLI's ``query sql`` when ``--limit`` is not given.
DEFAULT_MAX_ROWS = 1000

# Any mention of the pragma, as a statement or as the table-valued
# pragma_database_list(): it returns the absolute path of the database file.
_DATABASE_LIST = re.compile(r"database_list", re.IGNORECASE)

Params = Union[Sequence[Any], Mapping[str, Any], None]


def readonly_uri(db_path: Path) -> str:
    """SQLite ``mode=ro`` URI for *db_path*, percent-encoding the path.

    Formatting the raw path into ``file:{path}?mode=ro`` breaks on ``#``
    (starts the URI fragment, dropping ``?mode=ro`` and opening read-write),
    ``?`` and ``%``. ``Path.as_uri()`` encodes all three. (The views DSL's
    ``{sql: ...}`` selector opens its own connection with this.)
    """
    return Path(db_path).absolute().as_uri() + "?mode=ro"


@dataclass(frozen=True)
class SqlBounds:
    """Server-side bounds for ``execute_sql`` (contract C12 defaults)."""

    default_limit: int = DEFAULT_LIMIT
    max_limit: int = MAX_LIMIT
    max_bytes: int = DEFAULT_MAX_BYTES
    deadline_s: float = DEFAULT_DEADLINE_S

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "SqlBounds":
        """Defaults, overridden by ``BOOK_MEMEX_SQL_DEFAULT_LIMIT``,
        ``BOOK_MEMEX_SQL_MAX_LIMIT``, ``BOOK_MEMEX_SQL_MAX_BYTES`` and
        ``BOOK_MEMEX_SQL_DEADLINE_S`` in the server's environment."""
        env = os.environ if environ is None else environ
        base = cls()

        def pick(name: str, current, cast):
            raw = env.get(f"BOOK_MEMEX_SQL_{name}")
            if raw is None or raw.strip() == "":
                return current
            try:
                value = cast(raw)
            except ValueError:
                raise ValueError(f"BOOK_MEMEX_SQL_{name} must be a number, got {raw!r}") from None
            if value <= 0:
                raise ValueError(f"BOOK_MEMEX_SQL_{name} must be positive, got {raw!r}")
            return value

        return cls(
            default_limit=pick("DEFAULT_LIMIT", base.default_limit, int),
            max_limit=pick("MAX_LIMIT", base.max_limit, int),
            max_bytes=pick("MAX_BYTES", base.max_bytes, int),
            deadline_s=pick("DEADLINE_S", base.deadline_s, float),
        )


def _refuse_host_path_pragmas(sql: str) -> None:
    if isinstance(sql, str) and _DATABASE_LIST.search(sql):
        raise ReadOnlyQueryError(
            "not authorized: PRAGMA database_list is not permitted in a "
            "read-only query (it returns host paths)",
            "denied",
        )


def run_sql(
    db_path: Path,
    sql: str,
    params: Params = None,
    *,
    limit: Optional[int] = None,
    bounds: SqlBounds = SqlBounds(),
) -> Dict[str, Any]:
    """Run one read-only statement and return the C12 envelope.

    Raises :class:`ReadOnlyQueryError` (with SQLite's message, never a host
    path) for syntax errors, missing tables, denied operations, a deadline
    before the first row, or a first row larger than the byte cap.
    """
    _refuse_host_path_pragmas(sql)
    return run_readonly(
        Path(db_path),
        sql,
        params,
        limit=limit,
        default_limit=bounds.default_limit,
        max_limit=bounds.max_limit,
        max_bytes=bounds.max_bytes,
        deadline_s=bounds.deadline_s,
    )


# The authorizer every connection uses (kept under its old name for callers
# that imported it).
_sqlite_authorizer = readonly_authorizer


class ReadOnlySQLExecutor:
    """Execute read-only SQL against a library database (older result shape).

    Used by the CLI's ``query sql``. Same guards as :func:`run_sql`; the
    result keeps the pre-contract shape and errors come back as
    ``{"error": message}``.
    """

    def __init__(self, db_path: Path):
        self.db_path = db_path

    def execute(
        self,
        sql: str,
        params: Optional[List[Any]] = None,
        max_rows: int = DEFAULT_MAX_ROWS,
    ) -> Dict[str, Any]:
        """Run *sql*; return ``{columns, rows: [[...]], row_count}`` plus
        ``truncated: True`` when more rows exist, or ``{"error": msg}``."""
        if isinstance(max_rows, bool) or not isinstance(max_rows, int) or max_rows < 1:
            return {"error": "max_rows must be a positive integer"}
        try:
            _refuse_host_path_pragmas(sql)
            envelope = run_readonly(
                Path(self.db_path),
                sql,
                params,
                limit=max_rows,
                default_limit=max_rows,
                max_limit=max_rows,
                max_bytes=None,
                deadline_s=None,
            )
        except ReadOnlyQueryError as exc:
            if exc.code == "not_a_query":
                # The wording `query sql` users (and its tests) know.
                return {"error": "Only SELECT queries are allowed"}
            return {"error": str(exc)}
        columns = envelope["columns"]
        result: Dict[str, Any] = {
            "columns": columns,
            "rows": [[row[c] for c in columns] for row in envelope["rows"]],
            "row_count": envelope["row_count"],
        }
        if envelope["truncated"]:
            result["truncated"] = True
        return result
