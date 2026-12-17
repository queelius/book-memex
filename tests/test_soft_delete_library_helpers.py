"""Library stats, reading queue and virtual libraries respect soft delete.

Audit 2026-12-17, book-A-B21 (and the stats part of book-B-B6): stats
counted archived books, the reading queue listed them, and virtual-library
membership was a substring LIKE on the JSON text ("ai" matched "brain").
"""
import pytest

from book_memex.db.models import Author, Book, File, PersonalMetadata, Subject
from book_memex.library_db import Library
from book_memex.services.queue_service import ReadingQueueService


@pytest.fixture
def lib(tmp_path):
    lib = Library.open(tmp_path / "lib")
    yield lib
    lib.close()


def _book(lib, uid, *, author=None, subject=None, fmt=None, language="en"):
    b = Book(unique_id=uid, title=uid.upper(), language=language)
    if author:
        b.authors.append(Author(name=author, sort_name=author))
    if subject:
        b.subjects.append(Subject(name=subject))
    lib.session.add(b)
    lib.session.flush()
    if fmt:
        lib.session.add(File(book_id=b.id, path=f"files/{uid}.{fmt}", format=fmt, file_hash=uid))
    lib.session.commit()
    return b


def test_virtual_library_is_exact_membership(lib):
    a = _book(lib, "a")
    b = _book(lib, "b")
    lib.add_to_virtual_library(a.id, "brain")
    lib.add_to_virtual_library(b.id, "ai")
    lib.add_to_virtual_library(b.id, 'quote"d')

    assert [x.unique_id for x in lib.get_virtual_library("ai")] == ["b"]
    assert [x.unique_id for x in lib.get_virtual_library("brain")] == ["a"]
    assert [x.unique_id for x in lib.get_virtual_library('quote"d')] == ["b"]
    assert lib.get_virtual_library("a") == []


def test_virtual_library_hides_archived_books(lib):
    a = _book(lib, "a")
    b = _book(lib, "b")
    lib.add_to_virtual_library(a.id, "shelf")
    lib.add_to_virtual_library(b.id, "shelf")
    lib.add_to_virtual_library(a.id, "only-a")

    lib.delete_book(a.id)

    assert [x.unique_id for x in lib.get_virtual_library("shelf")] == ["b"]
    assert lib.list_virtual_libraries() == ["shelf"]
    # Membership itself is kept, so a restore brings it back.
    assert "only-a" in lib.session.query(PersonalMetadata).filter_by(book_id=a.id).one().personal_tags


def test_reading_queue_hides_archived_books(lib):
    a = _book(lib, "a")
    b = _book(lib, "b")
    lib.add_to_queue(a.id)
    lib.add_to_queue(b.id)

    lib.delete_book(a.id)

    assert [x.unique_id for x in lib.get_reading_queue()] == ["b"]
    svc = ReadingQueueService(lib.session)
    assert [x.unique_id for x in svc.get_queue()] == ["b"]
    assert svc.get_next().unique_id == "b"
    # The archived book keeps its queue position for a later restore.
    assert lib.session.query(PersonalMetadata).filter_by(book_id=a.id).one().queue_position == 1


def test_stats_count_live_books_only(lib):
    a = _book(lib, "a", author="Ann", subject="Logic", fmt="pdf", language="en")
    _book(lib, "b", author="Bob", subject="Poetry", fmt="epub", language="fr")
    lib.update_reading_status(a.id, "read")  # personal row created by import only
    lib.session.add(PersonalMetadata(book_id=a.id, reading_status="read"))
    lib.session.commit()

    before = lib.stats()
    assert before["total_books"] == 2
    assert before["total_files"] == 2
    assert before["read_count"] == 1

    lib.delete_book(a.id)
    after = lib.stats()

    assert after["total_books"] == 1
    assert after["total_authors"] == 1
    assert after["total_subjects"] == 1
    assert after["total_files"] == 1
    assert after["read_count"] == 0
    assert after["languages"] == {"fr": 1}
    assert after["formats"] == {"epub": 1}


def test_stats_skip_archived_files(lib):
    a = _book(lib, "a", fmt="pdf")
    f = lib.session.query(File).filter_by(book_id=a.id).one()
    from book_memex.core.soft_delete import archive
    archive(lib.session, f)
    lib.session.commit()
    stats = lib.stats()
    assert stats["total_books"] == 1
    assert stats["total_files"] == 0
    assert stats["formats"] == {}
