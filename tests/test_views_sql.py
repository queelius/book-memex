"""Views compile to SQL (audit book-B-P2/P5) and serializers batch-load (P1).

The statement-count tests pin the fix: before it, ``/api/views/all/books``
loaded the whole library into Python sets (191 statements on 5,000 books,
growing with the library) and ``/api/books?limit=50`` issued about two lazy
loads per book (156 statements). Synthetic data only.
"""

from datetime import datetime
import sqlite3
from contextlib import contextmanager

import pytest
from sqlalchemy import event
from typer.testing import CliRunner

from book_memex.cli import app as cli_app
from book_memex.db.models import Author, Book, File, PersonalMetadata, Subject
from book_memex.library_db import Library
from book_memex.views.dsl import ViewEvaluator
from book_memex.views.service import ViewService

runner = CliRunner()


def _seed(lib: Library, n: int) -> None:
    s = lib.session
    authors = [Author(name=f"Author {i}") for i in range(7)]
    subjects = [Subject(name=f"Subject {i}") for i in range(3)]
    s.add_all(authors + subjects)
    s.flush()
    for i in range(n):
        b = Book(unique_id=f"v{i:06d}", title=f"Title {(i * 37) % n:05d}",
                 language="en" if i % 3 else "de", publication_date=str(1950 + i % 60))
        b.authors.append(authors[i % 7])
        b.subjects.append(subjects[i % 3])
        if i % 11 == 0:
            b.archived_at = datetime(2026, 1, 1)
        s.add(b)
        s.flush()
        s.add(PersonalMetadata(book_id=b.id, reading_status="read" if i % 2 else "unread",
                               favorite=(i % 5 == 0), rating=(i % 6) or None))
        s.add(File(book_id=b.id, path=f"files/{i}.epub", format="epub", size_bytes=1,
                   file_hash=f"{i:064x}"))
    s.commit()


@pytest.fixture
def lib_factory(tmp_path):
    opened = []

    def make(n: int) -> Library:
        lib = Library.open(tmp_path / f"lib{n}")
        _seed(lib, n)
        opened.append(lib)
        return lib

    yield make
    for lib in opened:
        lib.close()


@contextmanager
def count_statements(lib: Library):
    engine = lib.session.get_bind()
    counter = {"n": 0}

    def _count(*_a, **_k):
        counter["n"] += 1

    event.listen(engine, "before_cursor_execute", _count)
    try:
        yield counter
    finally:
        event.remove(engine, "before_cursor_execute", _count)


def test_view_page_matches_full_evaluation(lib_factory):
    lib = lib_factory(60)
    ev = ViewEvaluator(lib.session)
    for definition in (
        {"select": "all"},
        {"select": {"filter": {"favorite": True}}, "order": {"by": "rating", "desc": True}},
        {"select": {"filter": {"not": {"language": "de"}}}, "order": {"by": "author"}},
        {"select": "all", "order": {"then": [{"by": "date", "desc": True}, {"by": "title"}]}},
    ):
        full = [tb.id for tb in ev.evaluate(definition)]
        assert len(full) == ev.count(definition)
        assert ev.evaluate_ids(definition) == full
        pages = []
        for offset in range(0, len(full) + 7, 7):
            page, total = ev.evaluate_page(definition, limit=7, offset=offset)
            assert total == len(full)
            pages.extend(tb.id for tb in page)
        assert pages == full


def test_archived_books_never_appear(lib_factory):
    lib = lib_factory(40)
    archived = {b.id for b in lib.session.query(Book).filter(Book.archived_at.isnot(None))}
    assert archived
    ev = ViewEvaluator(lib.session)
    for definition in ({"select": "all"}, {"select": {"ids": sorted(archived)}},
                       {"select": {"sql": "SELECT id FROM books"}},
                       {"select": {"filter": {"not": {"language": "zz"}}}}):
        assert not archived & set(ev.evaluate_ids(definition))


def test_ordering_is_unicode_case_insensitive(tmp_path):
    lib = Library.open(tmp_path / "lib")
    try:
        for i, title in enumerate(["Zulu", "émile", "Éclair", "apple", "Banana"]):
            lib.session.add(Book(unique_id=f"u{i}", title=title))
        lib.session.commit()
        ev = ViewEvaluator(lib.session)
        titles = [tb.title for tb in ev.evaluate({"select": "all"})]
        assert titles == sorted(titles, key=str.lower)
    finally:
        lib.close()


def test_sql_selector_accepts_cte_and_odd_paths(tmp_path):
    lib = Library.open(tmp_path / "odd#dir?x %41")
    try:
        _seed(lib, 12)
        ev = ViewEvaluator(lib.session)
        ids = ev.evaluate_ids({"select": {"sql": (
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 4) "
            "SELECT i FROM n")}})
        assert sorted(ids) == [2, 3, 4]  # book 1 is archived
        with pytest.raises(ValueError, match="SELECT query"):
            ev.evaluate_ids({"select": {"sql": "VALUES (1)"}})
        with pytest.raises(ValueError, match="single statement"):
            ev.evaluate_ids({"select": {"sql": "SELECT 1; SELECT 2"}})
        # A ';' inside a string literal is not a second statement.
        assert ev.evaluate_ids({"select": {"sql": "SELECT id FROM books WHERE title = 'a;b'"}}) == []
    finally:
        lib.close()
    # The read-only open never created a stray file next to the library.
    assert sorted(p.name for p in tmp_path.iterdir()) == ["odd#dir?x %41"]


def test_ids_selector_handles_many_ids(lib_factory):
    lib = lib_factory(30)
    ev = ViewEvaluator(lib.session)
    many = list(range(1, 40_000))  # above SQLite's bound-variable limit
    assert sorted(ev.evaluate_ids({"select": {"ids": many}})) == sorted(
        ev.evaluate_ids({"select": "all"}))


@pytest.mark.parametrize("n", [40, 160])
def test_view_page_statement_count_is_constant(lib_factory, n):
    lib = lib_factory(n)
    svc = ViewService(lib.session)
    with count_statements(lib) as counter:
        page, total = svc.evaluate_page("all", limit=10, offset=5)
        for tb in page:  # what the REST serializer touches
            _ = (tb.book.files, tb.book.covers, tb.book.personal, tb.book.authors)
    assert len(page) == 10 and total == n - len(range(0, n, 11))
    assert counter["n"] <= 12, counter["n"]


@pytest.mark.parametrize("n", [40, 160])
def test_user_view_page_stays_loaded_after_count_commit(lib_factory, n):
    lib = lib_factory(n)
    svc = ViewService(lib.session)
    svc.create("mine", definition={"select": {"filter": {"language": "en"}},
                                   "order": {"by": "title"}})
    with count_statements(lib) as counter:
        page, total = svc.evaluate_page("mine", limit=10, offset=2)
        for tb in page:  # what the REST serializer touches
            _ = (tb.book.title, tb.book.files, tb.book.covers, tb.book.personal,
                 tb.book.authors)
    assert len(page) == 10 and total == svc.count("mine")
    assert svc.get("mine").cached_count == total
    assert counter["n"] <= 15, counter["n"]


@pytest.mark.parametrize("n", [40, 160])
def test_rest_listing_statement_count_is_constant(lib_factory, n):
    from fastapi.testclient import TestClient
    from book_memex import server

    lib = lib_factory(n)
    # A user-defined view commits its cached count; before review B-R4 that
    # commit expired the page and the serializer reloaded every book
    # (253 statements at n=40).
    ViewService(lib.session).create("mine", definition={
        "select": {"filter": {"language": "en"}}, "order": {"by": "title"}})
    server.set_library(lib)
    client = TestClient(server.app)
    for url in ("/api/books?limit=25", "/api/views/all/books?limit=25&offset=3",
                "/api/views/top-rated/books?limit=25", "/api/views/mine/books?limit=25"):
        with count_statements(lib) as counter:
            r = client.get(url)
        assert r.status_code == 200, r.text
        assert counter["n"] <= 20, (url, counter["n"])


def test_view_page_endpoint_paginates_in_sql(lib_factory):
    from fastapi.testclient import TestClient
    from book_memex import server

    lib = lib_factory(30)
    server.set_library(lib)
    client = TestClient(server.app)
    everything = client.get("/api/views/all/books?limit=1000").json()
    page = client.get("/api/views/all/books?limit=5&offset=4").json()
    assert page["total"] == everything["total"]
    assert [b["id"] for b in page["items"]] == [b["id"] for b in everything["items"][4:9]]


def test_bulk_edit_view_selects_view_books(lib_factory):
    """`book bulk-edit --view` raised TypeError before (ViewService has no
    library_path argument and no evaluate_view)."""
    lib = lib_factory(12)
    path = lib.library_path
    favorites = ViewService(lib.session).evaluate_ids("favorites")
    lib.close()
    r = runner.invoke(cli_app, ["book", "bulk-edit", str(path), "--view", "favorites",
                                "--publisher", "Bulk Pub", "--yes"])
    assert r.exit_code == 0, r.output
    conn = sqlite3.connect(path / "library.db")
    try:
        changed = {i for (i,) in conn.execute("SELECT id FROM books WHERE publisher = 'Bulk Pub'")}
    finally:
        conn.close()
    assert changed == set(favorites) and changed

    r = runner.invoke(cli_app, ["book", "bulk-edit", str(path), "--view", "nope",
                                "--publisher", "X", "--yes"])
    assert r.exit_code == 1
    assert "not found" in r.output


def test_export_json_statement_count_is_constant(lib_factory, tmp_path):
    counts = []
    for n in (20, 80):
        lib = lib_factory(n)
        path = lib.library_path
        lib.close()
        engine_counter = {"n": 0}

        def _count(*_a, **_k):
            engine_counter["n"] += 1

        from sqlalchemy.engine import Engine
        event.listen(Engine, "before_cursor_execute", _count)
        try:
            r = runner.invoke(cli_app, ["export", "json", str(path), str(tmp_path / f"o{n}.json")])
        finally:
            event.remove(Engine, "before_cursor_execute", _count)
        assert r.exit_code == 0, r.output
        counts.append(engine_counter["n"])
    # Opening and migrating cost the same either way; per-book lazy loads
    # would add about 2 statements per book.
    assert counts[1] - counts[0] < 20, counts


# --- {sql: ...} selector deadline (review B-R6) -----------------------------

_SLOW_SQL = ("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n "
             "WHERE i < 300000) SELECT i FROM n")


def test_sql_selector_deadline_is_opt_in(lib_factory):
    """Local callers run a {sql: ...} selector to completion; a caller that
    sets a deadline (the REST API) gets an error when it is exceeded."""
    lib = lib_factory(12)
    definition = {"select": {"sql": _SLOW_SQL}}
    everything = ViewEvaluator(lib.session).evaluate_ids({"select": "all"})
    assert ViewEvaluator(lib.session).evaluate_ids(definition) == everything
    assert ViewService(lib.session).evaluator.sql_deadline_s is None
    with pytest.raises(ValueError, match="SQL"):
        ViewEvaluator(lib.session, sql_deadline_s=0.0001).evaluate_ids(definition)


def test_rest_bounds_sql_views_and_export_html_keeps_them(lib_factory, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from book_memex import server

    lib = lib_factory(12)
    svc = ViewService(lib.session)
    svc.create("slow", definition={"select": {"sql": _SLOW_SQL}})
    svc.create("broken", definition={"select": {"sql": "SELECT id FROM no_such_table"}})
    monkeypatch.setattr(ViewEvaluator, "SQL_SELECTOR_DEADLINE_S", 0.0001)
    server.set_library(lib)
    r = TestClient(server.app).get("/api/views/slow/books?limit=5")
    assert r.status_code == 404 and "SQL" in r.json()["detail"], r.text
    path = lib.library_path
    lib.close()

    out = tmp_path / "site.html"
    r = runner.invoke(cli_app, ["export", "html", str(path), str(out), "--no-files"])
    assert r.exit_code == 0, r.output
    html = out.read_text()
    assert '"slow"' in html  # the CLI export has no deadline
    assert "View 'broken' left out of the sidebar" in r.stderr
