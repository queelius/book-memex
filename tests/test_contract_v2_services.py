"""Service-level tests behind the contract-v2 MCP tools: tombstones on every
hard-delete path, book lifecycle, activity edge cases, SQL bounds and the
snippet term parser. Fixtures are synthetic."""

import pytest

from book_memex.db.models import Marginalia, ReadingSession, Tombstone, utc_stamp
from book_memex.library_db import Library
from book_memex.mcp.server import hard_delete_allowed
from book_memex.mcp.sql_executor import SqlBounds, run_sql
from book_memex.services.activity import parse_since, recent_activity
from book_memex.services.content_search import snippet_terms
from book_memex.services.marginalia_service import MarginaliaService
from book_memex.services.reading_session_service import ReadingSessionService


@pytest.fixture
def lib(tmp_path):
    lib = Library.open(tmp_path / "lib")
    src = tmp_path / "a.txt"
    src.write_text("Alpha text for a synthetic book.\n", encoding="utf-8")
    book = lib.add_book(src, metadata={"title": "Alpha", "creators": ["A. Writer"]},
                        extract_text=True)
    yield lib, book
    lib.close()


def _tombstones(lib):
    return {(t.uri, t.kind) for t in lib.session.query(Tombstone).all()}


def test_utc_stamp_form():
    from datetime import datetime, timezone, timedelta

    assert utc_stamp(datetime(2026, 1, 2, 3, 4, 5, 6)) == "2026-01-02T03:04:05.000006Z"
    aware = datetime(2026, 1, 2, 5, 4, 5, tzinfo=timezone(timedelta(hours=2)))
    assert utc_stamp(aware) == "2026-01-02T03:04:05.000000Z"


def test_library_hard_delete_writes_book_and_session_tombstones(lib):
    library, book = lib
    rs = ReadingSessionService(library.session).start(book_id=book.id)
    book_uri, rs_uri = book.uri, rs.uri
    library.delete_book(book.id, hard=True)
    assert _tombstones(library) == {(book_uri, "book"), (rs_uri, "reading")}
    (stamp,) = {t.deleted_at for t in library.session.query(Tombstone)}
    assert len(stamp) == 27 and stamp.endswith("Z")


def test_soft_delete_writes_no_tombstone_and_restore_book(lib):
    library, book = lib
    library.delete_book(book.id)
    assert library.session.get(type(book), book.id).archived_at is not None
    assert _tombstones(library) == set()
    assert library.restore_book(book.id) is True
    assert library.session.get(type(book), book.id).archived_at is None
    assert library.restore_book(999999) is False


def test_every_marginalia_delete_path_writes_a_tombstone(lib):
    library, book = lib
    svc = MarginaliaService(library.session)
    a = svc.create(content="a", book_ids=[book.id])
    b = svc.create(content="b", book_ids=[book.id])
    c = svc.create(content="c", book_ids=[book.id])
    uris = {a.uri, b.uri, c.uri}
    svc.hard_delete(a)
    assert svc.delete(b.id) is True
    assert svc.delete_all_for_book(book.id) == 1
    assert {u for u, kind in _tombstones(library) if kind == "marginalia"} == uris
    assert library.session.query(Marginalia).count() == 0


def test_reading_session_hard_delete_writes_a_tombstone(lib):
    library, book = lib
    svc = ReadingSessionService(library.session)
    rs = svc.start(book_id=book.id)
    uri = rs.uri
    svc.hard_delete(rs)
    assert _tombstones(library) == {(uri, "reading")}
    assert library.session.query(ReadingSession).count() == 0


def test_tombstone_is_rewritten_not_duplicated(lib):
    from book_memex.services.tombstones import record_tombstones

    library, _ = lib
    record_tombstones(library.session, [("book-memex://book/x", "book")])
    library.session.commit()
    record_tombstones(library.session, [("book-memex://book/x", "book")])
    library.session.commit()
    assert library.session.query(Tombstone).count() == 1


def test_activity_archive_is_not_an_edit(lib):
    library, book = lib
    svc = MarginaliaService(library.session)
    note = svc.create(content="n", book_ids=[book.id])
    svc.archive(note)
    events = recent_activity(library.session, limit=50)
    assert not any(e["kind"] == "marginalia" for e in events)
    events = recent_activity(library.session, include_archived=True, limit=50)
    seen = {e["event"] for e in events if e["kind"] == "marginalia"}
    assert seen == {"created", "archived"}


def test_parse_since():
    assert parse_since(None) is None
    assert parse_since("2026-01-02") == "2026-01-02 00:00:00.000000"
    assert parse_since("2026-01-02T05:00:00+02:00") == "2026-01-02 03:00:00.000000"
    with pytest.raises(ValueError):
        parse_since("yesterday")


def test_sql_bounds_from_env():
    b = SqlBounds.from_env({"BOOK_MEMEX_SQL_DEFAULT_LIMIT": "10",
                            "BOOK_MEMEX_SQL_DEADLINE_S": "1.5"})
    assert b.default_limit == 10 and b.deadline_s == 1.5 and b.max_limit == 5000
    assert SqlBounds.from_env({}) == SqlBounds()
    assert (SqlBounds().default_limit, SqlBounds().max_limit,
            SqlBounds().max_bytes, SqlBounds().deadline_s) == (500, 5000, 262144, 5.0)
    for bad in ("x", "0", "-3"):
        with pytest.raises(ValueError):
            SqlBounds.from_env({"BOOK_MEMEX_SQL_MAX_LIMIT": bad})


def test_run_sql_byte_limit(lib):
    library, _ = lib
    out = run_sql(library.db_path,
                  "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 400) "
                  "SELECT printf('%0500d', x) AS wide FROM c",
                  bounds=SqlBounds(max_bytes=20_000))
    assert out["truncated"] and out["reason"] == "byte_limit"
    assert 0 < out["row_count"] < 400


def test_hard_delete_switch():
    assert hard_delete_allowed({}) is False
    assert hard_delete_allowed({"BOOK_MEMEX_MCP_HARD_DELETE": "0"}) is False
    assert hard_delete_allowed({"BOOK_MEMEX_MCP_HARD_DELETE": "true"}) is False
    assert hard_delete_allowed({"BOOK_MEMEX_MCP_HARD_DELETE": "1"}) is True


@pytest.mark.parametrize("expr, terms", [
    ('"don\'t" "panic"', ["don't", "panic"]),
    ('"say" """hi"""', ["say", "hi"]),
    ('"Bayes"*', ["bayes"]),
    ("NEAR(quick brown, 2)", ["quick", "brown,", "2"]),
    ("title:Foo OR bar*", ["title", "foo", "bar"]),
    ("", []),
])
def test_snippet_terms(expr, terms):
    assert snippet_terms(expr) == terms


def test_scope_sql_matches_the_python_property(lib):
    """``marginalia_scope_sql`` must classify like ``Marginalia.scope``,
    including a JSON ``position`` of None (stored as the text 'null')."""
    from sqlalchemy import text

    from book_memex.mcp.tools import list_marginalia_impl
    from book_memex.services.activity import marginalia_scope_sql

    library, book = lib
    svc = MarginaliaService(library.session)
    notes = [
        svc.create(content="collection", book_ids=[]),
        svc.create(content="book note", book_ids=[book.id], position=None),
        svc.create(content="highlight", book_ids=[book.id], position={"cfi": "x"}),
        svc.create(content="page", book_ids=[book.id], page_number=3),
    ]
    stored = dict(library.session.execute(text(
        "SELECT uuid, position FROM marginalia")).all())
    assert stored[notes[1].uuid] in (None, "null")
    sql = f"SELECT m.uuid, {marginalia_scope_sql('m')} FROM marginalia m"
    by_sql = dict(library.session.execute(text(sql)).all())
    assert by_sql == {n.uuid: n.scope for n in notes}
    only = list_marginalia_impl(library.session, scope="collection_note")["marginalia"]
    assert [m["id"] for m in only] == [notes[0].uuid]


def test_search_books_loads_a_constant_number_of_queries(tmp_path):
    """Result summaries read files and personal metadata; they load in one
    query each, not one per book (audit P8, review plan item)."""
    from sqlalchemy import event

    from book_memex.db.models import Book, File, PersonalMetadata
    from book_memex.mcp.tools import search_books_impl

    def statements(n):
        lib = Library.open(tmp_path / f"lib{n}")
        try:
            for i in range(n):
                book = Book(unique_id=f"b{n}-{i}", title=f"Shared title {i}")
                lib.session.add(book)
                lib.session.flush()
                lib.session.add(File(book_id=book.id, path=f"f{i}.txt", format="txt",
                                     file_hash=f"h{n}-{i}", size_bytes=1))
                lib.session.add(PersonalMetadata(book_id=book.id, rating=3))
            lib.session.commit()
            lib.session.expire_all()
            seen = []
            engine = lib.session.get_bind()
            listener = lambda *a, **k: seen.append(a[2])  # noqa: E731
            event.listen(engine, "before_cursor_execute", listener)
            try:
                out = search_books_impl(lib.session, query="Shared", limit=50)
            finally:
                event.remove(engine, "before_cursor_execute", listener)
            assert len(out["books"]) == n
            assert all(b["formats"] == ["txt"] and b["rating"] == 3 for b in out["books"])
            return len(seen)
        finally:
            lib.close()

    assert statements(3) == statements(12)
