"""``list_changes`` (memex contract C16, optional tool; plan section 12 P1):
upserts and tombstones at or after a time, ordered by (time, uri), paged by
an opaque cursor, on the change time ``get_record_kinds`` declares."""
from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import text

from book_memex.db.change_cursor import CURSOR_STEP
from book_memex.db.models import Book, Marginalia, ReadingSession, utc_now, utc_stamp
from book_memex.library_db import Library
from book_memex.mcp.tools import list_changes_impl
from book_memex.services.arkiv_import import import_arkiv
from book_memex.services.book_lifecycle import hard_delete_book
from book_memex.services.marginalia_service import MarginaliaService
from book_memex.services.reading_session_service import ReadingSessionService


@pytest.fixture
def lib(tmp_path):
    library = Library.open(tmp_path / "lib")
    yield library
    library.close()


def _book(lib, uid, title="A book"):
    book = Book(unique_id=uid, title=title)
    lib.session.add(book)
    lib.session.commit()
    return book


def _age(lib, when="2026-01-01 00:00:00.000000"):
    """Make every record look written long ago."""
    for table in ("books", "marginalia", "reading_sessions"):
        lib.session.execute(text(f"UPDATE {table} SET changed_at = :t"), {"t": when})
    lib.session.commit()


def _all(lib, **kw):
    out = list_changes_impl(lib.session, **kw)
    return [(u["kind"], u["uri"]) for u in out["upserts"]], out


def test_upserts_archived_and_tombstones_after_since(lib):
    keep = _book(lib, "keep")
    gone = _book(lib, "gone")
    _book(lib, "old")
    note = MarginaliaService(lib.session).create(content="n", book_ids=[keep.id])
    rs = ReadingSessionService(lib.session).start(keep.id)
    _age(lib)
    since = utc_stamp(utc_now() - timedelta(seconds=1))

    MarginaliaService(lib.session).archive(lib.session.get(Marginalia, note.id))
    ReadingSessionService(lib.session).end(rs.uuid)
    hard_delete_book(lib.session, lib.session.get(Book, gone.id))
    lib.session.commit()

    upserts, out = _all(lib, since=since)
    assert sorted(upserts) == sorted([("marginalia", note.uri), ("reading", rs.uri)])
    archived = {u["uri"]: u["archived_at"] for u in out["upserts"]}
    assert archived[note.uri] and archived[note.uri].endswith("Z")
    assert archived[rs.uri] is None
    assert out["tombstones"] == [{"uri": "book-memex://book/gone", "kind": "book",
                                  "deleted_at": out["tombstones"][0]["deleted_at"]}]
    assert out["has_more"] is False and out["next_cursor"] is None
    times = [u["updated_at"] for u in out["upserts"]] + [out["tombstones"][0]["deleted_at"]]
    assert all(t.endswith("Z") and t >= since for t in times)


def test_without_since_everything_in_time_order(lib):
    for i in range(3):
        _book(lib, f"b{i}")
    upserts, out = _all(lib)
    assert [u for _, u in upserts] == [f"book-memex://book/b{i}" for i in range(3)]
    stamps = [u["updated_at"] for u in out["upserts"]]
    assert stamps == sorted(stamps)


def test_cursor_pages_without_gaps_or_repeats(lib):
    for i in range(7):
        _book(lib, f"p{i}")
    _age(lib)                       # one shared time: the uri breaks the tie
    seen, cursor, calls = [], None, 0
    while True:
        out = list_changes_impl(lib.session, limit=3, cursor=cursor)
        seen += [u["uri"] for u in out["upserts"]]
        calls += 1
        if calls == 2:
            _book(lib, "late")          # written while paging: comes after the cursor
        if not out["has_more"]:
            break
        cursor = out["next_cursor"]
    assert seen == sorted(f"book-memex://book/p{i}" for i in range(7)) + ["book-memex://book/late"]


def test_a_merge_with_past_edit_times_is_listed(lib, tmp_path):
    # Review F2: the bundle's June edit time must not hide today's merge.
    bundle = tmp_path / "b.jsonl"
    bundle.write_text(json.dumps({"kind": "marginalia", "uuid": "n9", "content": "x",
                                  "created_at": "2026-05-01T00:00:00Z",
                                  "updated_at": "2026-06-01T00:00:00Z"}) + "\n")
    since = utc_stamp(utc_now() - timedelta(seconds=1))
    import_arkiv(lib, bundle, merge=True)
    upserts, _ = _all(lib, since=since)
    assert upserts == [("marginalia", "book-memex://marginalia/n9")]


def test_before_lib_migrate_the_edit_time_is_used(lib):
    _book(lib, "e1")
    lib.session.execute(text("UPDATE books SET changed_at = NULL, "
                             "updated_at = '2025-03-01 00:00:00.000000'"))
    lib.session.execute(text("DELETE FROM heavy_migrations WHERE name = :n"), {"n": CURSOR_STEP})
    lib.session.commit()
    _, out = _all(lib, since="2025-02-01T00:00:00Z")
    assert out["upserts"][0]["updated_at"] == "2025-03-01T00:00:00.000000Z"
    assert _all(lib, since="2025-04-01T00:00:00+02:00")[0] == []


def test_ids_are_escaped_like_get_record(lib):
    _book(lib, "odd%id#1")
    upserts, _ = _all(lib)
    assert upserts == [("book", "book-memex://book/odd%25id%231")]


@pytest.mark.parametrize("kw", [{"since": "yesterday"}, {"cursor": "not-a-cursor"}])
def test_bad_input_is_an_error(lib, kw):
    with pytest.raises(ValueError):
        list_changes_impl(lib.session, **kw)
