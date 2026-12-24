"""Content indexer: run an extractor over a File and write BookContent rows.

Atomic per-file reindex: old rows for the file are deleted and new rows
inserted inside one SAVEPOINT, so a failed extraction leaves the previous
rows (and the caller's transaction) intact. FTS triggers keep
book_content_fts in sync automatically.

Every file of a book is indexed, not only the primary one (audit
book-A-B18). The outcome and extractor version are recorded on the file
(``files.content_index_version`` / ``content_index_status``) so a repair
run can skip files that are already current.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from sqlalchemy.orm import Session

from book_memex.db.models import Book, BookContent, File
from book_memex.services.content_extraction import (
    Segment, get_extractor,
)

#: Order in which a book's files are indexed and listed: the primary-file
#: preference (PDF, EPUB, ...), then the file id.
FORMAT_ORDER = {"pdf": 0, "epub": 1, "mobi": 2, "azw3": 3}


def ordered_files(book: Book, *, include_archived: bool = False) -> list:
    """A book's files in the stable indexing order."""
    files = [f for f in book.files if include_archived or f.archived_at is None]
    return sorted(files, key=lambda f: (FORMAT_ORDER.get((f.format or "").lower(), 99), f.id))


def current_extractor_version(book_format: str) -> Optional[str]:
    """The version string of the extractor for a format, or None."""
    try:
        return get_extractor(book_format or "").version
    except ValueError:
        return None


logger = logging.getLogger(__name__)


@dataclass
class IndexResult:
    file_id: Optional[int]
    status: str  # "ok" | "unsupported_format" | "extractor_error" | "no_text_layer"
    segments_written: int
    extractor_version: Optional[str]
    detail: Optional[str] = None


@dataclass
class ExtractedPayload:
    """Pure extraction result produced without touching a DB session (safe for workers)."""
    status: str  # "ok" | "unsupported_format" | "missing_file" | "extractor_error" | "no_text_layer" | "empty"
    extractor_version: Optional[str]
    segments: list[Segment]
    detail: Optional[str] = None


def _aggregate_status(statuses: set[str], segments_written: int) -> str:
    if "ok" in statuses:
        return "ok"
    if statuses == {"no_text_layer"}:
        return "no_text_layer"
    if not segments_written:
        return "empty"
    return "ok"


def extract_file_payload(book_format: str, file_path: Path) -> ExtractedPayload:
    """Run the format extractor in isolation (no DB access; picklable for worker pools)."""
    try:
        extractor = get_extractor(book_format)
    except ValueError as exc:
        return ExtractedPayload(
            status="unsupported_format",
            extractor_version=None,
            segments=[],
            detail=str(exc),
        )

    if not file_path.is_file():
        return ExtractedPayload(
            status="missing_file",
            extractor_version=extractor.version,
            segments=[],
            detail="file not found",
        )

    try:
        segments = list(extractor.extract(file_path))
    except Exception as exc:
        return ExtractedPayload(
            status="extractor_error",
            extractor_version=extractor.version,
            segments=[],
            detail=f"{type(exc).__name__}: {exc}",
        )

    statuses = {seg.extraction_status for seg in segments}
    return ExtractedPayload(
        status=_aggregate_status(statuses, len(segments)),
        extractor_version=extractor.version,
        segments=segments,
    )


class ContentIndexer:
    """Extract + persist book segments for a File row."""

    def __init__(self, session: Session, library_path: Optional[Path] = None):
        self.session = session
        self.library_path = library_path

    def write_payload(
        self, file_row: File, payload: ExtractedPayload, *, commit: bool = True
    ) -> IndexResult:
        """Persist a pre-extracted :class:`ExtractedPayload` atomically for ``file_row``."""
        if payload.status in ("unsupported_format", "missing_file", "extractor_error"):
            if payload.status == "unsupported_format":
                logger.info(
                    "skip unsupported format %r for file_id=%s: %s",
                    file_row.format, file_row.id, payload.detail,
                )
            elif payload.status == "missing_file":
                logger.warning(
                    "file_id=%s is missing on disk; previous segments kept",
                    file_row.id,
                )
            else:
                logger.warning(
                    "content extraction failed for file_id=%s (%s); previous segments kept",
                    file_row.id, payload.detail,
                )
            self._record_state(file_row, payload.extractor_version, payload.status, commit)
            return IndexResult(
                file_id=file_row.id,
                status=payload.status,
                segments_written=0,
                extractor_version=payload.extractor_version,
                detail=payload.detail,
            )

        with self.session.begin_nested():
            self.session.query(BookContent).filter(
                BookContent.file_id == file_row.id
            ).delete(synchronize_session=False)
            for seg in payload.segments:
                self.session.add(BookContent(
                    file_id=file_row.id,
                    content=seg.text,
                    segment_type=seg.segment_type,
                    segment_index=seg.segment_index,
                    title=seg.title,
                    anchor=seg.anchor,
                    start_page=seg.start_page,
                    end_page=seg.end_page,
                    extractor_version=payload.extractor_version,
                    extraction_status=seg.extraction_status,
                ))
            self.session.flush()

        self._record_state(file_row, payload.extractor_version, payload.status, commit)
        return IndexResult(
            file_id=file_row.id,
            status=payload.status,
            segments_written=len(payload.segments),
            extractor_version=payload.extractor_version,
        )

    def index_file(self, file_row: File, *, commit: bool = True) -> IndexResult:
        """Extract content from `file_row` and write BookContent rows.

        Replaces any existing BookContent rows for the file. The delete and
        the inserts run inside a SAVEPOINT: an extractor error rolls back
        only that savepoint (the file keeps its previous segments) and never
        the caller's transaction. Before 2026-12 this called
        ``session.rollback()``, which discarded the whole in-progress import
        (book, file, extracted text) while ``add_book`` still reported
        success (audit 2026-12-17, book-A-B1).

        ``commit=True`` (the default, for the reindex commands) commits
        after a successful index. Callers that own a larger transaction,
        such as ``ImportService.import_file``, pass ``commit=False``. (The
        stdlib sqlite3 driver does not emit BEGIN before a SAVEPOINT, so a
        savepoint opened first used to end in a commit; ``db.session`` now
        emits the BEGIN, so the SAVEPOINT always nests in the caller's
        transaction.) Returns an IndexResult summarizing the outcome.
        """
        try:
            extractor = get_extractor(file_row.format)
        except ValueError as exc:
            logger.info(
                "skip unsupported format %r for file_id=%s: %s",
                file_row.format, file_row.id, exc,
            )
            self._record_state(file_row, None, "unsupported_format", commit)
            return IndexResult(
                file_id=file_row.id,
                status="unsupported_format",
                segments_written=0,
                extractor_version=None,
                detail=str(exc),
            )

        file_path = self._resolve_path(file_row)
        if not file_path.is_file():
            logger.warning("file_id=%s is missing on disk; previous segments kept", file_row.id)
            self._record_state(file_row, extractor.version, "missing_file", commit)
            return IndexResult(
                file_id=file_row.id,
                status="missing_file",
                segments_written=0,
                extractor_version=extractor.version,
                detail="file not found",
            )

        segments_written = 0
        statuses: set[str] = set()
        try:
            with self.session.begin_nested():
                # Clear existing rows for this file (idempotent reindex).
                self.session.query(BookContent).filter(
                    BookContent.file_id == file_row.id
                ).delete(synchronize_session=False)
                for seg in extractor.extract(file_path):
                    row = BookContent(
                        file_id=file_row.id,
                        content=seg.text,
                        segment_type=seg.segment_type,
                        segment_index=seg.segment_index,
                        title=seg.title,
                        anchor=seg.anchor,
                        start_page=seg.start_page,
                        end_page=seg.end_page,
                        extractor_version=extractor.version,
                        extraction_status=seg.extraction_status,
                    )
                    self.session.add(row)
                    segments_written += 1
                    statuses.add(seg.extraction_status)
                self.session.flush()
        except Exception as exc:
            logger.warning(
                "content extraction failed for file_id=%s (%s); previous segments kept",
                file_row.id, type(exc).__name__,
            )
            logger.debug("extractor error detail", exc_info=True)
            self._record_state(file_row, extractor.version, "extractor_error", commit)
            return IndexResult(
                file_id=file_row.id,
                status="extractor_error",
                segments_written=0,
                extractor_version=extractor.version,
                detail=str(exc),
            )

        status = _aggregate_status(statuses, segments_written)
        self._record_state(file_row, extractor.version, status, commit)

        return IndexResult(
            file_id=file_row.id,
            status=status,
            segments_written=segments_written,
            extractor_version=extractor.version,
        )

    def index_book(self, book: Book, *, commit: bool = True) -> list:
        """Index every live file of ``book`` in :func:`ordered_files` order."""
        return [self.index_file(f, commit=commit) for f in ordered_files(book)]

    def _record_state(self, file_row: File, version: Optional[str], status: str,
                      commit: bool) -> None:
        file_row.content_index_version = version
        file_row.content_index_status = status
        self.session.flush()
        if commit:
            self.session.commit()

    def _resolve_path(self, file_row: File) -> Path:
        """Absolute path to the file on disk."""
        rel = Path(file_row.path)
        if rel.is_absolute():
            return rel
        if self.library_path is None:
            return rel
        return self.library_path / rel
