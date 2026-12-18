"""Soft-deleted books stay out of the personal-metadata and queue counts
(Wave 1 follow-up), and status dates are written in UTC (book-A-B23)."""
from datetime import datetime, timedelta

import pytest

from book_memex.db.models import Book, PersonalMetadata
from book_memex.library_db import Library
from book_memex.services.personal_metadata_service import PersonalMetadataService
from book_memex.services.queue_service import ReadingQueueService


@pytest.fixture
def lib(tmp_path):
    library = Library.open(tmp_path / "lib")
    for uid, archived in (("live", False), ("gone", True)):
        book = Book(unique_id=uid, title=uid,
                    archived_at=datetime(2024, 1, 1) if archived else None)
        library.session.add(book)
        library.session.flush()
        library.session.add(PersonalMetadata(
            book_id=book.id, favorite=True, rating=4, reading_status="read",
            queue_position=1 if uid == "live" else 2))
    library.session.commit()
    yield library
    library.close()


def test_personal_getters_and_stats_skip_archived_books(lib):
    service = PersonalMetadataService(lib.session)
    assert [b.unique_id for b in service.get_favorites()] == ["live"]
    assert [b.unique_id for b in service.get_by_status("read")] == ["live"]
    assert [b.unique_id for b in service.get_by_rating(3)] == ["live"]
    stats = service.get_stats()
    assert stats["total_with_metadata"] == 1
    assert stats["favorites_count"] == 1
    assert stats["in_queue"] == 1
    assert stats["by_status"] == {"read": 1}
    assert stats["by_rating"] == {4: 1}


def test_queue_count_matches_the_queue(lib):
    queue = ReadingQueueService(lib.session)
    assert queue.count() == len(queue.get_queue()) == 1


def test_status_dates_are_utc(lib):
    from datetime import timezone

    service = PersonalMetadataService(lib.session)
    book = lib.session.query(Book).filter_by(unique_id="live").one()
    service.set_reading_status(book.id, "unread")
    book.personal.date_started = None
    before = datetime.now(timezone.utc).replace(tzinfo=None)
    service.set_reading_status(book.id, "reading")
    service.set_reading_status(book.id, "read")
    after = datetime.now(timezone.utc).replace(tzinfo=None)
    for value in (book.personal.date_started, book.personal.date_finished):
        assert before - timedelta(seconds=1) <= value <= after + timedelta(seconds=1)
    lib.update_reading_status(book.id, "read")
    assert before - timedelta(seconds=1) <= book.personal.date_finished
    assert book.personal.date_finished <= datetime.now(timezone.utc).replace(tzinfo=None)
