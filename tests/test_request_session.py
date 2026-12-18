"""Web handlers: sync work off the event loop, one session per request (book-B-B20).

Before, 40 handlers were `async def` while doing only blocking database and
file work, so a folder import or a big listing stalled every other request,
including the reader's static files. And the sync handlers that did run on
worker threads left their thread-local session open, holding a pooled
connection: a burst of 30 requests held all 15 and the next one failed after
a 30 s wait. Synthetic data only.
"""

import ast
import sqlite3
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from book_memex import opds, server
from book_memex.db.models import Book
from book_memex.library_db import Library
from book_memex.request_session import RequestSessionRoute, with_request_session

SRC = Path(server.__file__).resolve().parent


def _route_functions(path: Path, decorator_prefix: str):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                ast.unparse(d).startswith(decorator_prefix) for d in node.decorator_list):
            yield node


@pytest.mark.parametrize("path,prefix", [(SRC / "server.py", "app."), (SRC / "opds.py", "router.")])
def test_no_async_handler_without_an_await(path, prefix):
    """An async handler that never awaits blocks the event loop; make it def."""
    offenders = [
        n.name for n in _route_functions(path, prefix)
        if isinstance(n, ast.AsyncFunctionDef)
        and not any(isinstance(x, (ast.Await, ast.AsyncFor, ast.AsyncWith)) for x in ast.walk(n))
    ]
    assert offenders == []


def test_every_route_releases_its_session():
    routes = [r for r in server.app.routes if hasattr(r, "endpoint") and hasattr(r, "dependant")]
    assert routes
    assert all(isinstance(r, RequestSessionRoute) for r in routes)
    assert all(getattr(r.endpoint, "_releases_session", False) for r in routes)


@pytest.fixture
def lib(tmp_path):
    lib = Library.open(tmp_path / "lib")
    lib.session.add(Book(unique_id="rs1", title="Before"))
    lib.session.commit()
    server.set_library(lib)
    opds.set_library(lib)
    try:
        yield lib
    finally:
        lib.close()


@pytest.mark.parametrize("url", ["/api/marginalia?book_id=1", "/api/books?limit=5", "/opds/all"])
def test_burst_of_requests_holds_no_connections(lib, url):
    """30 concurrent requests on one long-lived client (as under uvicorn)."""
    engine = lib.session.get_bind()
    errors = []
    with TestClient(server.app) as client:
        def hit():
            try:
                r = client.get(url, timeout=60)
                if r.status_code != 200:
                    errors.append(r.status_code)
            except Exception as exc:  # pool timeout surfaces here
                errors.append(type(exc).__name__)

        threads = [threading.Thread(target=hit) for _ in range(30)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        assert engine.pool.checkedout() == 0


def test_change_from_another_process_is_visible(lib):
    with TestClient(server.app) as client:
        (book,) = client.get("/api/books?limit=5").json()["items"]
        conn = sqlite3.connect(lib.library_path / "library.db")
        try:
            conn.execute("UPDATE books SET title = 'After' WHERE unique_id = 'rs1'")
            conn.commit()
        finally:
            conn.close()
        for _ in range(3):  # whichever worker thread serves it
            assert client.get(f"/api/books/{book['id']}").json()["title"] == "After"
            assert "After" in client.get("/opds/all").text


def test_handler_session_is_closed_on_return(lib):
    seen = {}

    def handler():
        s = lib.session()  # this thread's Session
        s.query(Book).count()
        seen["session"] = s
        seen["in_tx_during"] = s.in_transaction()
        return "ok"

    wrapped = with_request_session(handler)
    t = threading.Thread(target=wrapped)
    t.start()
    t.join()
    assert seen["in_tx_during"] is True
    # remove() closed it: no transaction, no connection held.
    assert seen["session"].in_transaction() is False


def test_wrapping_is_idempotent():
    def f():
        return 1

    once = with_request_session(f)
    assert with_request_session(once) is once


def test_release_targets_the_served_library_not_the_last_opened(lib, tmp_path):
    """Each Library has its own session registry (track A, book-A-B13), and
    `db.session`'s "current" database is whichever library was opened last.
    Opening (or closing) another library in the server process must not stop
    the served library's request sessions from being released."""
    engine = lib.session.get_bind()
    other = Library.open(tmp_path / "other")   # becomes the current database
    try:
        with TestClient(server.app) as client:
            for _ in range(20):
                assert client.get("/api/books?limit=5").status_code == 200
            assert engine.pool.checkedout() == 0
    finally:
        other.close()                          # no current database now
    with TestClient(server.app) as client:
        for _ in range(20):
            assert client.get("/opds/all").status_code == 200
        assert engine.pool.checkedout() == 0
