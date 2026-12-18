"""Import is one transaction; a failed content index never undoes it.

Audit 2026-12-17:
- book-A-B1: ContentIndexer.index_file called ``session.rollback()`` on an
  extractor error, inside import_file's open transaction. The new Book,
  File and extracted text vanished, add_book still returned a (transient)
  Book, and the copied file stayed under ``files/``.
- book-A-B20: re-adding a soft-deleted book's file silently returned the
  archived book, which stayed hidden.
"""
import logging
import shutil

import pytest

from book_memex.db.models import Book, BookContent, File
from book_memex.library_db import Library
from book_memex.services import content_extraction
from book_memex.services.content_indexer import ContentIndexer
from book_memex.services.import_service import ImportOutcome


@pytest.fixture
def lib(tmp_path):
    lib = Library.open(tmp_path / "lib")
    yield lib
    lib.close()


def _library_files(lib):
    root = lib.library_path / "files"
    return sorted(p for p in root.rglob("*") if p.is_file())


def test_corrupt_pdf_still_imports_without_segments(lib, tmp_path):
    """The original repro: a '.pdf' that is not a PDF."""
    bad = tmp_path / "corrupt.pdf"
    bad.write_bytes(b"not really a pdf " * 100)

    book = lib.add_book(bad, {"title": "Corrupt Book", "creators": ["X"]})

    assert book is not None
    assert lib.last_import_outcome == ImportOutcome.IMPORTED
    lib.session.expire_all()
    assert lib.session.query(Book).count() == 1
    assert lib.session.query(File).count() == 1
    assert lib.session.query(BookContent).count() == 0
    assert len(_library_files(lib)) == 1


def test_extractor_error_keeps_the_import(lib, tmp_path, monkeypatch):
    class Exploding:
        version = "boom-v1"

        def supports(self, fmt):
            return True

        def extract(self, path):
            yield content_extraction.Segment(
                segment_type="text", segment_index=0, title=None,
                anchor={"offset": 0, "length": 1}, text="partial",
            )
            raise RuntimeError("extractor exploded mid-file")

    monkeypatch.setattr(
        "book_memex.services.content_indexer.get_extractor", lambda fmt: Exploding()
    )
    src = tmp_path / "notes.txt"
    src.write_text("some text " * 50)

    book = lib.add_book(src, {"title": "Notes", "creators": ["A"]})

    assert book is not None
    lib.session.expire_all()
    assert lib.session.query(Book).filter_by(title="Notes").count() == 1
    assert lib.session.query(File).count() == 1
    # The half-written segment was rolled back with the savepoint.
    assert lib.session.query(BookContent).filter_by(extractor_version="boom-v1").count() == 0
    assert lib.session.query(BookContent).filter_by(content="partial").count() == 0


def test_failed_import_adds_nothing_and_removes_the_copy(lib, tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("text extraction blew up")

    monkeypatch.setattr(lib.import_service.text_service, "extract_full_text", fail)
    src = tmp_path / "notes.txt"
    src.write_text("some text " * 50)

    assert lib.add_book(src, {"title": "Notes", "creators": ["A"]}) is None
    assert lib.last_import_outcome == ImportOutcome.FAILED
    assert lib.session.query(Book).count() == 0
    assert lib.session.query(File).count() == 0
    assert _library_files(lib) == []


def test_rollback_inside_import_is_reported_as_failure(lib, tmp_path, monkeypatch):
    """A component that rolls back the caller's transaction (the old
    indexer bug) must not produce a phantom success."""
    def rollback(file, session):
        session.rollback()

    monkeypatch.setattr(lib.import_service.text_service, "extract_full_text", rollback)
    src = tmp_path / "notes.txt"
    src.write_text("some text " * 50)

    assert lib.add_book(src, {"title": "Notes", "creators": ["A"]}) is None
    assert lib.last_import_outcome == ImportOutcome.FAILED
    assert lib.session.query(Book).count() == 0
    assert _library_files(lib) == []


def test_reindex_failure_keeps_previous_segments(lib, sample_epub, monkeypatch):
    src = lib.library_path.parent / "to-import.epub"
    shutil.copy(sample_epub, src)
    book = lib.add_book(src, {"title": "Phase 2 Sample", "creators": ["T"]})
    file_row = book.primary_file
    before = lib.session.query(BookContent).filter_by(file_id=file_row.id).count()
    assert before == 3

    class Broken:
        version = "epub-v1"

        def extract(self, path):
            raise RuntimeError("corrupt archive")

    monkeypatch.setattr(
        "book_memex.services.content_indexer.get_extractor", lambda fmt: Broken()
    )
    result = ContentIndexer(lib.session, lib.library_path).index_file(file_row)

    assert result.status == "extractor_error"
    lib.session.expire_all()
    assert lib.session.query(BookContent).filter_by(file_id=file_row.id).count() == before


def test_index_file_commit_false_joins_the_callers_transaction(lib, sample_epub):
    """Like import_file: the caller has already written in this transaction."""
    src = lib.library_path.parent / "to-import.epub"
    shutil.copy(sample_epub, src)
    book = lib.add_book(src, {"title": "Phase 2 Sample", "creators": ["T"]}, extract_text=False)
    file_row = book.primary_file

    book.title = "Uncommitted title"
    lib.session.flush()
    result = ContentIndexer(lib.session, lib.library_path).index_file(file_row, commit=False)
    assert result.segments_written == 3
    lib.session.rollback()

    assert lib.session.query(BookContent).filter_by(file_id=file_row.id).count() == 0
    assert lib.session.get(Book, book.id).title == "Phase 2 Sample"


# --- book-A-B20: archived duplicates are reported, not silently returned ---


def test_readding_file_of_archived_book_reports_archived_duplicate(lib, tmp_path, caplog):
    src = tmp_path / "t.txt"
    src.write_text("some text " * 50)
    book = lib.add_book(src, {"title": "Txt", "creators": ["A"]})
    assert lib.last_import_outcome == ImportOutcome.IMPORTED

    lib.add_book(src, {"title": "Txt", "creators": ["A"]})
    assert lib.last_import_outcome == ImportOutcome.DUPLICATE

    lib.delete_book(book.id)  # soft delete
    with caplog.at_level(logging.WARNING, logger="book_memex.services.import_service"):
        again = lib.add_book(src, {"title": "Txt", "creators": ["A"]})

    assert again.id == book.id
    assert again.archived_at is not None  # not silently restored
    assert lib.last_import_outcome == ImportOutcome.ARCHIVED_DUPLICATE
    assert any("soft-deleted" in r.getMessage() for r in caplog.records)
    assert lib.get_all_books() == []


def test_new_format_of_archived_book_reports_archived_duplicate(lib, tmp_path):
    meta = {"title": "Same Book", "creators": ["A"]}
    txt = tmp_path / "book.txt"
    txt.write_text("text version " * 40)
    book = lib.add_book(txt, meta)
    lib.delete_book(book.id)

    md = tmp_path / "book.md"
    md.write_text("markdown version " * 40)
    again = lib.add_book(md, meta)

    assert again.id == book.id
    assert lib.last_import_outcome == ImportOutcome.ARCHIVED_DUPLICATE
    lib.session.expire_all()
    assert lib.session.query(File).filter_by(book_id=book.id).count() == 2
    assert lib.session.get(Book, book.id).archived_at is not None


def test_new_format_of_live_book_reports_added_format(lib, tmp_path):
    meta = {"title": "Same Book", "creators": ["A"]}
    txt = tmp_path / "book.txt"
    txt.write_text("text version " * 40)
    lib.add_book(txt, meta)
    md = tmp_path / "book.md"
    md.write_text("markdown version " * 40)
    lib.add_book(md, meta)
    assert lib.last_import_outcome == ImportOutcome.ADDED_FORMAT


def test_missing_source_is_failed(lib, tmp_path):
    assert lib.add_book(tmp_path / "nope.txt", {"title": "X"}) is None
    assert lib.last_import_outcome == ImportOutcome.FAILED


def test_last_outcome_is_per_thread(lib, tmp_path):
    import threading

    src = tmp_path / "t.txt"
    src.write_text("some text " * 50)
    lib.add_book(src, {"title": "Txt", "creators": ["A"]})
    assert lib.last_import_outcome == ImportOutcome.IMPORTED

    seen = []
    t = threading.Thread(target=lambda: seen.append(lib.last_import_outcome))
    t.start()
    t.join()
    assert seen == [None]  # another request thread has its own outcome


def test_failed_import_removes_the_extracted_cover(lib, sample_epub, monkeypatch):
    """Wave 1 follow-up: the copy was removed on failure, the extracted cover
    and its thumbnail were not."""
    def fail(*args, **kwargs):
        raise RuntimeError("text extraction blew up")

    monkeypatch.setattr(lib.import_service.text_service, "extract_full_text", fail)

    def fake_cover(source_path, book, file):
        cover = lib.import_service._get_cover_path(file.file_hash, "png")
        cover.write_bytes(b"png")
        thumbs = lib.library_path / "covers" / "thumbnails"
        thumbs.mkdir(parents=True, exist_ok=True)
        (thumbs / f"{file.file_hash}_thumb.jpg").write_bytes(b"jpg")

    monkeypatch.setattr(lib.import_service, "_extract_cover", fake_cover)
    src = lib.library_path.parent / "cover-test.epub"
    shutil.copy(sample_epub, src)

    assert lib.add_book(src, {"title": "Cover", "creators": ["A"]}) is None
    covers = lib.library_path / "covers"
    assert [p for p in covers.rglob("*") if p.is_file()] == []


def test_import_records_file_times_in_utc(lib, tmp_path):
    """book-A-B23: file times were local wall-clock time."""
    import os
    from datetime import datetime, timezone

    src = tmp_path / "utc.txt"
    src.write_text("utc " * 50)
    stamp = 1_700_000_000  # 2023-11-14T22:13:20Z
    os.utime(src, (stamp, stamp))
    book = lib.add_book(src, {"title": "UTC", "creators": ["A"]})
    expected = datetime.fromtimestamp(stamp, timezone.utc).replace(tzinfo=None)
    assert book.files[0].modified_date == expected
