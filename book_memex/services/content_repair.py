"""Content-index repair: an explicit, resumable rebuild of ``book_content``.

Why (audit 2026-12-17, book-A-B2, B18): a library that went through
migration 11 while an empty ``book_content`` table already existed kept its
segments in the legacy ``text_chunks`` table, which nothing reads, and
``book_content`` stayed empty, so content search, ``get_segments`` and
fragment resolution found nothing. Imports also indexed only the primary
file of a book. Migration 11 now handles a not-yet-upgraded library; a
library that already recorded it needs this repair. Nothing runs it on
open: on the live library it extracts thousands of files and takes hours.

:func:`repair_content` re-extracts every live file of every live book
(all formats, in :func:`~book_memex.services.content_indexer.ordered_files`
order) and commits per file, so an interrupted run resumes where it
stopped: a file whose recorded extractor version
(``files.content_index_version``) is current is skipped unless ``force``.
A file indexed before that column existed is recognized by its segments'
``extractor_version`` and only has its state recorded.

:func:`finalize_content_repair` then drops ``text_chunks`` and runs
``VACUUM`` to give the space back. It refuses while files are pending,
checks free space (a snapshot plus a VACUUM copy), writes a backup-API
snapshot, and needs every other connection closed (stop ``mcp``/``serve``).

Run it from a shell (:data:`REPAIR_COMMAND`)::

    book-memex lib repair-content LIBRARY [--limit N] [--force]
    book-memex lib repair-content LIBRARY --status
    book-memex lib repair-content LIBRARY --finalize

``python -m book_memex.services.content_repair LIBRARY ...`` takes the same
options and runs the same body (:func:`run_repair_command`), with the
interpreter of the environment book-memex is installed in. Every message
that recommends the repair names it through :data:`REPAIR_COMMAND`.
"""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
import logging
import shutil
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session, selectinload

from book_memex.db.models import Book, BookContent, File
from book_memex.services.content_indexer import (
    ContentIndexer, IndexResult, current_extractor_version,
    extract_file_payload, ordered_files,
)

logger = logging.getLogger(__name__)

LEGACY_TABLE = "text_chunks"

#: The shell command that runs the repair (see the module doc). Messages
#: name it through this constant.
REPAIR_COMMAND = "book-memex lib repair-content <library>"

#: Outcomes worth listing in the report (the file has no searchable text).
PROBLEM_STATUSES = frozenset({"extractor_error", "missing_file", "no_text_layer"})


class RepairIncompleteError(RuntimeError):
    """Finalize was asked for while files still need indexing."""


@dataclass
class RepairReport:
    files_total: int = 0
    files_skipped: int = 0          # already current
    files_recorded: int = 0         # indexed before the state column; state recorded
    files_indexed: int = 0          # extracted in this run
    segments_written: int = 0
    by_status: Counter = field(default_factory=Counter)
    problems: List[Dict[str, Any]] = field(default_factory=list)  # file_id, book_id, format, status

    def as_dict(self) -> Dict[str, Any]:
        return {
            "files_total": self.files_total,
            "files_skipped": self.files_skipped,
            "files_recorded": self.files_recorded,
            "files_indexed": self.files_indexed,
            "segments_written": self.segments_written,
            "by_status": dict(self.by_status),
            "problems": self.problems,
        }


def _table_exists(session: Session, name: str) -> bool:
    return session.execute(
        text("SELECT 1 FROM sqlite_master WHERE type='table' AND name=:n"), {"n": name}
    ).first() is not None


def legacy_chunk_rows(session: Session) -> int:
    """Rows left in the legacy ``text_chunks`` table (0 when it is gone)."""
    if not _table_exists(session, LEGACY_TABLE):
        return 0
    return int(session.execute(text(f"SELECT COUNT(*) FROM {LEGACY_TABLE}")).scalar() or 0)


def _live_files(session: Session, include_archived: bool) -> List[File]:
    q = session.query(Book).options(selectinload(Book.files)).order_by(Book.id)
    if not include_archived:
        q = q.filter(Book.archived_at.is_(None))
    files: List[File] = []
    for book in q:
        files.extend(ordered_files(book, include_archived=include_archived))
    return files


def _segment_versions(session: Session) -> Dict[int, str]:
    """Map file_id -> single extractor_version for files whose segments share one."""
    rows = session.execute(
        text(
            "SELECT file_id, MIN(extractor_version), MAX(extractor_version) "
            "FROM book_content GROUP BY file_id"
        )
    ).all()
    return {
        fid: lo
        for fid, lo, hi in rows
        if lo is not None and lo == hi
    }


def file_is_current(session: Session, file_row: File) -> bool:
    """True when the current extractor has already been run on the file,
    whatever the outcome (a missing file or an extractor error is reported,
    not retried, until ``force``)."""
    if file_row.content_index_status is None:
        return False
    current = current_extractor_version(file_row.format)
    if current is None:  # no extractor for this format: nothing to do
        return file_row.content_index_status == "unsupported_format"
    return file_row.content_index_version == current


def pending_files(session: Session, *, include_archived: bool = False) -> List[File]:
    """Live files whose index is missing or from an older extractor."""
    seg_versions = _segment_versions(session)
    return [f for f in _live_files(session, include_archived)
            if not file_is_current(session, f)
            and seg_versions.get(f.id) != current_extractor_version(f.format)]


def _record_index_result(report: RepairReport, file_row: File, result: IndexResult) -> None:
    report.files_indexed += 1
    report.segments_written += result.segments_written
    report.by_status[result.status] += 1
    if result.status in PROBLEM_STATUSES:
        report.problems.append({
            "file_id": file_row.id, "book_id": file_row.book_id,
            "format": file_row.format, "status": result.status,
        })


def repair_content(
    session: Session,
    library_path: Path,
    *,
    force: bool = False,
    include_archived: bool = False,
    limit: Optional[int] = None,
    workers: int = 1,
    progress: Optional[Callable[[int, int, File, Optional[IndexResult]], None]] = None,
) -> RepairReport:
    """Index every live file whose index is not current; commit per file.

    ``limit`` stops after that many extractions (a bounded batch; run again
    to continue). ``workers > 1`` extracts files in parallel worker processes
    while keeping SQLite writes single-threaded in this process.
    ``progress(done, total, file, result)`` is called per file (``result``
    is None for a skipped one).
    """
    library_path = Path(library_path)
    indexer = ContentIndexer(session, library_path=library_path)
    files = _live_files(session, include_archived)
    seg_versions = {} if force else _segment_versions(session)
    report = RepairReport(files_total=len(files))

    if workers <= 1:
        for n, file_row in enumerate(files, start=1):
            result: Optional[IndexResult] = None
            current = current_extractor_version(file_row.format)
            if not force and file_is_current(session, file_row):
                report.files_skipped += 1
                report.by_status[file_row.content_index_status] += 1
            elif (not force and current is not None
                  and file_row.content_index_status is None
                  and seg_versions.get(file_row.id) == current):
                # Indexed before the state column existed, by today's extractor.
                file_row.content_index_version = current
                file_row.content_index_status = "ok"
                session.commit()
                report.files_recorded += 1
                report.by_status["ok"] += 1
            elif limit is not None and report.files_indexed >= limit:
                break
            else:
                result = indexer.index_file(file_row, commit=True)
                _record_index_result(report, file_row, result)
            if progress is not None:
                progress(n, len(files), file_row, result)
        return report

    # Multi-worker path: skip/record fast in main process, extract pending files
    # in parallel workers, write to SQLite atomically per file in main process.
    to_extract: List[File] = []
    done = 0
    for file_row in files:
        current = current_extractor_version(file_row.format)
        if not force and file_is_current(session, file_row):
            report.files_skipped += 1
            report.by_status[file_row.content_index_status] += 1
            done += 1
            if progress is not None:
                progress(done, len(files), file_row, None)
        elif (not force and current is not None
              and file_row.content_index_status is None
              and seg_versions.get(file_row.id) == current):
            file_row.content_index_version = current
            file_row.content_index_status = "ok"
            session.commit()
            report.files_recorded += 1
            report.by_status["ok"] += 1
            done += 1
            if progress is not None:
                progress(done, len(files), file_row, None)
        else:
            if limit is not None and len(to_extract) >= limit:
                break
            to_extract.append(file_row)

    if not to_extract:
        return report

    max_in_flight = max(workers * 3, 4)
    it = iter(to_extract)
    in_flight: Dict[Any, File] = {}

    def _submit_next(pool: ProcessPoolExecutor) -> bool:
        try:
            f_row = next(it)
        except StopIteration:
            return False
        resolved = indexer._resolve_path(f_row)
        fut = pool.submit(extract_file_payload, f_row.format or "", resolved)
        in_flight[fut] = f_row
        return True

    with ProcessPoolExecutor(max_workers=workers) as pool:
        while len(in_flight) < max_in_flight and _submit_next(pool):
            pass
        while in_flight:
            completed, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
            for fut in completed:
                f_row = in_flight.pop(fut)
                try:
                    payload = fut.result()
                except Exception as exc:
                    from book_memex.services.content_indexer import ExtractedPayload
                    payload = ExtractedPayload(
                        status="extractor_error",
                        extractor_version=current_extractor_version(f_row.format or ""),
                        segments=[],
                        detail=f"{type(exc).__name__}: {exc}",
                    )
                result = indexer.write_payload(f_row, payload, commit=True)
                _record_index_result(report, f_row, result)
                done += 1
                if progress is not None:
                    progress(done, len(files), f_row, result)
                _submit_next(pool)
    return report


def coverage(session: Session, *, include_archived: bool = False) -> Dict[str, Any]:
    """Per-status counts of live files, files still pending, legacy rows."""
    files = _live_files(session, include_archived)
    statuses = Counter(f.content_index_status or "unrecorded" for f in files)
    pending = pending_files(session, include_archived=include_archived)
    return {
        "files": len(files),
        "by_status": dict(statuses),
        "pending": len(pending),
        "segments": int(session.query(BookContent).count()),
        "legacy_chunk_rows": legacy_chunk_rows(session),
    }


def _legacy_objects(conn) -> List[tuple]:
    """(type, name) of the legacy table and FTS tables built over it."""
    rows = conn.execute(text(
        "SELECT type, name, sql FROM sqlite_master WHERE type IN ('table', 'view')"
    )).all()
    found = []
    for kind, name, sql in rows:
        body = (sql or "").replace('"', "'").lower()
        if name == LEGACY_TABLE or f"content='{LEGACY_TABLE}'" in body.replace(" ", ""):
            found.append((kind, name))
    return found


def finalize_content_repair(
    library_path: Path,
    *,
    require_complete: bool = True,
    snapshot: bool = True,
    vacuum: bool = True,
) -> Dict[str, Any]:
    """Drop ``text_chunks`` (and FTS tables over it), then ``VACUUM``.

    Refuses (:class:`RepairIncompleteError`) while live files are pending,
    unless ``require_complete`` is false. Checks free space for the
    snapshot and the VACUUM copy (each about the database size), writes the
    snapshot, and needs exclusive access: stop ``mcp``/``serve`` first.
    Returns what it did.
    """
    from book_memex.db.heavy_migrations import (
        SPACE_MARGIN_BYTES, InsufficientSpaceError, snapshot_before_heavy,
    )
    from book_memex.db.session import make_engine
    from sqlalchemy.orm import sessionmaker

    library_path = Path(library_path)
    db_path = library_path / "library.db"
    engine = make_engine(db_path)
    try:
        session = sessionmaker(bind=engine)()
        try:
            pending = len(pending_files(session))
            legacy_rows = legacy_chunk_rows(session)
        finally:
            session.close()
        if pending and require_complete:
            raise RepairIncompleteError(
                f"{pending} live files still need indexing; run "
                f"`{REPAIR_COMMAND}` until none are pending"
            )
        with engine.connect() as conn:
            objects = _legacy_objects(conn)
        out: Dict[str, Any] = {
            "pending_files": pending, "legacy_chunk_rows": legacy_rows,
            "dropped": [name for _, name in objects], "snapshot": None,
            "vacuumed": False,
            "size_before": db_path.stat().st_size,
        }
        if not objects and not vacuum:
            return out

        size = db_path.stat().st_size
        need = size * ((1 if snapshot else 0) + (1 if vacuum else 0)) + SPACE_MARGIN_BYTES
        free = shutil.disk_usage(library_path).free
        if free < need:
            raise InsufficientSpaceError(
                f"finalizing needs about {need // (1024 * 1024)} MiB free next to "
                f"library.db (a snapshot and a VACUUM copy), but only "
                f"{free // (1024 * 1024)} MiB is free"
            )
        if snapshot:
            out["snapshot"] = str(snapshot_before_heavy(library_path, reason="pre-finalize"))

        with engine.begin() as conn:
            for kind, name in objects:
                if kind == "table":
                    conn.exec_driver_sql(f'DROP TABLE IF EXISTS "{name}"')
                else:
                    conn.exec_driver_sql(f'DROP VIEW IF EXISTS "{name}"')
        if vacuum:
            raw = engine.raw_connection()
            try:
                raw.driver_connection.isolation_level = None  # VACUUM needs autocommit
                raw.driver_connection.execute("VACUUM")
            finally:
                raw.close()
            out["vacuumed"] = True
        out["size_after"] = db_path.stat().st_size
        return out
    finally:
        engine.dispose()


def warn_if_repair_needed(session: Session) -> Optional[str]:
    """A one-line warning when the library still needs the repair, else None.

    Cheap (two existence checks), so ``Library.open`` can call it.
    """
    try:
        legacy = _table_exists(session, LEGACY_TABLE) and session.execute(
            text(f"SELECT EXISTS (SELECT 1 FROM {LEGACY_TABLE})")).scalar()
        if not legacy:
            return None
        empty = not session.execute(text("SELECT EXISTS (SELECT 1 FROM book_content)")).scalar()
    except Exception:  # noqa: BLE001 - a warning must never break open
        return None
    if empty:
        return ("this library's content index is in the legacy text_chunks table, which "
                "nothing reads (content search finds nothing); run "
                f"`{REPAIR_COMMAND}` (resumable)")
    return ("this library still holds the legacy text_chunks table; after "
            f"`{REPAIR_COMMAND} --status` reports nothing pending, "
            f"`{REPAIR_COMMAND} --finalize` drops it")


# ---------------------------------------------------------------------------
# Shell entry point
# ---------------------------------------------------------------------------


def run_repair_command(
    library_path: Path,
    *,
    status: bool = False,
    finalize: bool = False,
    force: bool = False,
    limit: Optional[int] = None,
    workers: int = 1,
    include_archived: bool = False,
    open_library: Optional[Callable[[Path], Any]] = None,
    progress: Optional[Callable[[int, int, File, Optional[IndexResult]], None]] = None,
) -> Dict[str, Any]:
    """Body of ``book-memex lib repair-content`` and of :func:`main`.

    ``status`` reports coverage and pending files and changes nothing;
    ``finalize`` drops ``text_chunks`` and VACUUMs (raises
    :class:`RepairIncompleteError` while files are pending and
    ``InsufficientSpaceError`` when space is short). Otherwise runs
    :func:`repair_content` and adds ``pending`` to its report.
    ``open_library(path)`` opens the library (default ``Library.open``; the
    CLI passes its guarded opener). Returns the JSON-ready report.
    """
    if status and finalize:
        raise ValueError("--status and --finalize cannot be combined")
    library_path = Path(library_path)
    if finalize:
        return finalize_content_repair(library_path)

    if open_library is None:
        from book_memex.library_db import Library

        open_library = Library.open
    lib = open_library(library_path)
    try:
        if status:
            return coverage(lib.session, include_archived=include_archived)
        report = repair_content(
            lib.session, library_path, force=force,
            include_archived=include_archived, limit=limit, workers=workers,
            progress=progress,
        )
        out = report.as_dict()
        out["pending"] = len(pending_files(lib.session, include_archived=include_archived))
        return out
    finally:
        lib.close()


def main(argv: Optional[List[str]] = None) -> int:
    """Run the repair, report coverage or finalize; print a JSON report.

    Exit status 0 on success, 1 when finalize refuses (files pending, not
    enough free space) or the library does not exist.
    """
    import argparse
    import json
    import sys

    from book_memex._display import TerminalSafeLogFilter, clean
    from book_memex.db.heavy_migrations import InsufficientSpaceError

    parser = argparse.ArgumentParser(
        prog="python -m book_memex.services.content_repair",
        description="Rebuild the per-segment content index (book_content) of a "
                    "book-memex library, resumably; then drop the legacy text_chunks "
                    "table with --finalize. Same as `book-memex lib repair-content`.",
    )
    parser.add_argument("library", type=Path, help="library directory (holds library.db)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--status", action="store_true",
                      help="report index coverage and pending files; change nothing")
    mode.add_argument("--finalize", action="store_true",
                      help="drop text_chunks and VACUUM (stop serve and mcp first; "
                           "refuses while files are pending)")
    parser.add_argument("--force", action="store_true",
                        help="re-extract files that are already current")
    parser.add_argument("--limit", type=int, default=None,
                        help="stop after this many extractions (run again to continue)")
    parser.add_argument("--workers", type=int, default=1,
                        help="parallel extraction worker processes (default 1)")
    parser.add_argument("--include-archived", action="store_true",
                        help="also index files of archived books")
    args = parser.parse_args(argv)

    library_path = args.library.expanduser()
    if not (library_path / "library.db").is_file():
        print(f"error: no library.db in {clean(library_path)}", file=sys.stderr)
        return 1

    def progress(done: int, total: int, _file: File, result) -> None:
        if result is not None or done == total or done % 100 == 0:
            print(f"\r{done}/{total} files", end="", file=sys.stderr, flush=True)

    # Extractor libraries warn through logging, and pypdf names a PDF's own
    # dictionary keys, which can hold any byte. With no handler configured,
    # logging's last-resort handler printed them raw; this one prints the
    # same "%(message)s" lines cleaned (closure D15).
    root = logging.getLogger()
    handler = None
    if not root.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.addFilter(TerminalSafeLogFilter())
        root.addHandler(handler)
    try:
        out = run_repair_command(
            library_path, status=args.status, finalize=args.finalize,
            force=args.force, limit=args.limit, workers=max(1, args.workers),
            include_archived=args.include_archived, progress=progress,
        )
    except (RepairIncompleteError, InsufficientSpaceError) as exc:
        print(f"error: {clean(exc)}", file=sys.stderr)
        return 1
    finally:
        if handler is not None:
            root.removeHandler(handler)
    if not (args.status or args.finalize):
        print(file=sys.stderr)
    # ensure_ascii (the default) writes every control and non-ASCII
    # character as \uXXXX: a file's format or a snapshot path is inert on a
    # terminal, and a pipe gets the same bytes (D15b).
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    # Run the package copy of main, not this __main__ copy, so the classes
    # it raises and catches are the ones the rest of book_memex uses.
    from book_memex.services.content_repair import main as _main

    raise SystemExit(_main())
