"""update_books reports a book as updated only when its changes persisted.

Audit 2026-12-17, book-A-B19: ``updated.append`` ran before the savepoint
flushed, so a NOT NULL or type error listed the book under both
``updated`` and ``errors``; DateTime columns rejected the ISO strings MCP
clients send.
"""
from datetime import datetime

import pytest

from book_memex.db.models import Book
from book_memex.library_db import Library
from book_memex.mcp.tools import update_books_impl


@pytest.fixture
def lib_book(tmp_path):
    lib = Library.open(tmp_path / "lib")
    book = Book(unique_id="u1", title="One")
    lib.session.add(book)
    lib.session.commit()
    yield lib, book.id
    lib.close()


def test_not_null_violation_is_only_an_error(lib_book):
    lib, bid = lib_book
    r = update_books_impl(lib.session, {str(bid): {"title": None}})
    assert r["updated"] == []
    assert "NOT NULL" in r["errors"][bid]
    lib.session.expire_all()
    assert lib.session.get(Book, bid).title == "One"


def test_bad_float_is_only_an_error(lib_book):
    lib, bid = lib_book
    r = update_books_impl(lib.session, {str(bid): {"rating": "five stars"}})
    assert r["updated"] == []
    assert bid in r["errors"]
    lib.session.expire_all()
    pm = lib.session.get(Book, bid).personal
    assert pm is None or pm.rating is None


def test_iso_strings_are_accepted_for_datetime_columns(lib_book):
    lib, bid = lib_book
    r = update_books_impl(
        lib.session,
        {str(bid): {"date_finished": "2026-01-02", "date_started": "2025-12-01T08:30:00Z"}},
    )
    assert r == {"updated": [bid], "errors": {}}
    lib.session.expire_all()
    pm = lib.session.get(Book, bid).personal
    assert pm.date_finished == datetime(2026, 1, 2)
    assert pm.date_started == datetime(2025, 12, 1, 8, 30)  # stored as naive UTC



class _Py310Datetime(datetime):
    """``datetime`` whose ``fromisoformat`` rejects a trailing ``Z``, as
    Python 3.10 does (3.11 relaxed it). pyproject allows >=3.10."""

    @classmethod
    def fromisoformat(cls, value):
        if value[-1:] in ("Z", "z"):
            raise ValueError(f"Invalid isoformat string: {value!r}")
        return super().fromisoformat(value)


@pytest.mark.parametrize("stamp", ["2025-12-01T08:30:00Z", "2025-12-01T08:30:00z"])
def test_zulu_suffix_is_accepted_on_python_310(lib_book, monkeypatch, stamp):
    import book_memex.mcp.tools as tools

    monkeypatch.setattr(tools, "datetime", _Py310Datetime)
    lib, bid = lib_book
    r = update_books_impl(lib.session, {str(bid): {"date_started": stamp}})
    assert r == {"updated": [bid], "errors": {}}
    lib.session.expire_all()
    assert lib.session.get(Book, bid).personal.date_started == datetime(2025, 12, 1, 8, 30)

def test_unparseable_datetime_is_an_error(lib_book):
    lib, bid = lib_book
    r = update_books_impl(lib.session, {str(bid): {"date_finished": "last tuesday"}})
    assert r["updated"] == []
    assert "date_finished" in r["errors"][bid]


def test_failure_rolls_back_only_that_book(lib_book):
    lib, bid = lib_book
    other = Book(unique_id="u2", title="Two")
    lib.session.add(other)
    lib.session.commit()
    r = update_books_impl(
        lib.session,
        {str(bid): {"title": None}, str(other.id): {"title": "Two, revised"}},
    )
    assert r["updated"] == [other.id]
    assert list(r["errors"]) == [bid]
    lib.session.expire_all()
    assert lib.session.get(Book, other.id).title == "Two, revised"
    assert lib.session.get(Book, bid).title == "One"


def test_validation_errors_unchanged(lib_book):
    lib, bid = lib_book
    r = update_books_impl(
        lib.session,
        {str(bid): {"bogus_field": 1}, "999": {"title": "x"}, "abc": {"title": "y"}},
    )
    assert r["updated"] == []
    assert "Unknown fields" in r["errors"][bid]
    assert "not found" in r["errors"][999]
    assert "Invalid book ID" in r["errors"]["abc"]
