"""The C16 change cursor is the local clock, also after an arkiv import or
``--merge`` (review F2, 2026-12-17).

``updated_at`` is the edit time: a merge writes the bundle's (often earlier)
edit time there, because the next merge's last-writer-wins comparison reads
it. A sync that asked "updated_at >= watermark" missed a note merged today
with a June edit time. ``changed_at`` is stamped by this archive on every
write and is what ``get_record_kinds`` declares once ``lib migrate`` has
filled it (a new library has).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text

from book_memex.db.models import (
    Book, Marginalia, PersonalMetadata, ReadingSession, utc_now,
)
from book_memex.library_db import Library
from book_memex.mcp.tools import get_record_kinds_impl, get_schema_impl
from book_memex.services.arkiv_import import import_arkiv


@pytest.fixture
def lib(tmp_path):
    library = Library.open(tmp_path / "lib")
    yield library
    library.close()


def _bundle(tmp_path, records, name):
    path = tmp_path / name
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return path


def _cursor(lib, kind):
    kinds = {k["kind"]: k for k in get_record_kinds_impl(lib.session)["kinds"]}
    return kinds[kind]["table"], kinds[kind]["id_column"], kinds[kind]["updated_column"]


def _changed_since(lib, kind, watermark):
    """What the federation's incremental discovery reads (memex
    recipes/extract.incremental_sql): the declared column, via julianday."""
    table, id_column, column = _cursor(lib, kind)
    rows = lib.session.execute(text(
        f"SELECT {id_column} FROM {table} WHERE julianday({column}) >= julianday(:w)"
    ), {"w": watermark}).all()
    return sorted(r[0] for r in rows)


def _stamp(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S.%f")


def _seed(lib, tmp_path):
    book = {"kind": "book", "unique_id": "u1", "title": "Zebra",
            "updated_at": "2026-01-01T00:00:00Z"}
    note = {"kind": "marginalia", "uuid": "n1", "content": "v1",
            "book_uris": ["book-memex://book/u1"],
            "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z"}
    session = {"kind": "reading", "uuid": "r1", "book_uri": "book-memex://book/u1",
               "start_time": "2026-01-01T10:00:00Z"}
    import_arkiv(lib, _bundle(tmp_path, [book, note, session], "seed.jsonl"))
    # Everything the seed wrote happened "long ago" for the sync below.
    for table in ("books", "marginalia", "reading_sessions"):
        lib.session.execute(text(f"UPDATE {table} SET changed_at = '2026-01-01 00:00:00.000000'"))
    lib.session.commit()


def test_a_new_library_declares_changed_at(lib):
    for kind in ("book", "marginalia", "reading"):
        assert _cursor(lib, kind)[2] == "changed_at"
    tables = get_schema_impl(lib.session)["tables"]
    for table in ("books", "marginalia", "reading_sessions"):
        cols = {c["name"]: c for c in tables[table]["columns"]}
        assert cols["changed_at"]["change_cursor"] is True
        assert "change_cursor" not in cols["updated_at"]


def test_a_merge_with_past_edit_times_is_seen_after_the_watermark(lib, tmp_path):
    _seed(lib, tmp_path)
    watermark = _stamp(utc_now() - timedelta(seconds=1))
    bundle = [
        {"kind": "book", "unique_id": "u1", "title": "Zebra, 2nd ed.",
         "updated_at": "2026-06-01T00:00:00Z"},
        {"kind": "marginalia", "uuid": "n1", "content": "June edit",
         "book_uris": ["book-memex://book/u1"],
         "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-06-01T00:00:00Z"},
        {"kind": "marginalia", "uuid": "n2", "content": "new in May",
         "book_uris": ["book-memex://book/u1"],
         "created_at": "2026-05-01T00:00:00Z", "updated_at": "2026-05-01T00:00:00Z"},
        {"kind": "reading", "uuid": "r1", "book_uri": "book-memex://book/u1",
         "start_time": "2026-01-01T10:00:00Z", "end_time": "2026-01-01T11:00:00Z",
         "updated_at": "2026-06-01T00:00:00Z"},
    ]
    stats = import_arkiv(lib, _bundle(tmp_path, bundle, "merge.jsonl"), merge=True)
    assert stats["books_updated"] == 1 and stats["marginalia_updated"] == 1
    assert stats["marginalia_added"] == 1 and stats["reading_updated"] == 1

    assert _changed_since(lib, "book", watermark) == ["u1"]
    assert _changed_since(lib, "marginalia", watermark) == ["n1", "n2"]
    assert _changed_since(lib, "reading", watermark) == ["r1"]

    # The edit times are the bundle's, for the next merge's comparison.
    lib.session.expire_all()
    note = lib.session.query(Marginalia).filter_by(uuid="n1").one()
    assert note.updated_at == datetime(2026, 6, 1)
    assert lib.session.query(Book).one().updated_at == datetime(2026, 6, 1)
    assert lib.session.query(ReadingSession).one().updated_at == datetime(2026, 6, 1)


def test_a_merge_that_changes_nothing_is_not_a_change(lib, tmp_path):
    _seed(lib, tmp_path)
    watermark = _stamp(utc_now() - timedelta(seconds=1))
    older = {"kind": "marginalia", "uuid": "n1", "content": "stale",
             "created_at": "2025-01-01T00:00:00Z", "updated_at": "2025-01-01T00:00:00Z"}
    import_arkiv(lib, _bundle(tmp_path, [older], "older.jsonl"), merge=True)
    assert _changed_since(lib, "marginalia", watermark) == []


def test_link_and_personal_changes_move_the_cursor(lib, tmp_path):
    _seed(lib, tmp_path)
    watermark = _stamp(utc_now() - timedelta(seconds=1))
    other = Book(unique_id="u2", title="Other")
    lib.session.add(other)
    lib.session.commit()
    note = lib.session.query(Marginalia).filter_by(uuid="n1").one()
    note.books.append(other)                       # a link change only
    book = lib.session.query(Book).filter_by(unique_id="u1").one()
    lib.session.add(PersonalMetadata(book_id=book.id, rating=4))
    lib.session.commit()
    assert _changed_since(lib, "marginalia", watermark) == ["n1"]
    assert _changed_since(lib, "book", watermark) == ["u1", "u2"]


def test_archive_and_restore_move_the_cursor(lib, tmp_path):
    from book_memex.services.marginalia_service import MarginaliaService

    _seed(lib, tmp_path)
    watermark = _stamp(utc_now() - timedelta(seconds=1))
    svc = MarginaliaService(lib.session)
    note = lib.session.query(Marginalia).filter_by(uuid="n1").one()
    svc.archive(note)
    assert _changed_since(lib, "marginalia", watermark) == ["n1"]
    lib.session.execute(text("UPDATE marginalia SET changed_at = '2026-01-01 00:00:00'"))
    lib.session.commit()
    svc.restore(lib.session.query(Marginalia).filter_by(uuid="n1").one())
    assert _changed_since(lib, "marginalia", watermark) == ["n1"]


def test_an_imported_book_keeps_the_bundle_edit_time(lib, tmp_path):
    # A new book takes the bundle's edit time, so a later --merge of a newer
    # edit (still before today) wins; it used to compare against the time
    # of the first import and lose.
    _seed(lib, tmp_path)
    assert lib.session.query(Book).one().updated_at == datetime(2026, 1, 1)
