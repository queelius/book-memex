"""Network imports through book_memex.remote_import (audit book-B-B25, B27, B28).

HTTP is served by httpx.MockTransport; nothing leaves the machine.
"""

import sqlite3
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from book_memex import remote_import
from book_memex.cli import app
from book_memex.library_db import Library

runner = CliRunner()
ISBN = "978-0-306-40615-7"
GB = {"totalItems": 1, "items": [{"volumeInfo": {
    "title": "Synthetic ISBN Book", "authors": ["Ann Author"], "language": "en"}}]}


def _rows(lib_path, sql):
    conn = sqlite3.connect(lib_path / "library.db")
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


@pytest.fixture
def mock_http(monkeypatch):
    """Route every httpx client created by book-memex code to a handler."""
    state = {"handler": lambda request: httpx.Response(404), "requests": []}

    def handler(request):
        state["requests"].append(request)
        return state["handler"](request)

    transport = httpx.MockTransport(handler)
    orig_sync, orig_async = httpx.Client.__init__, httpx.AsyncClient.__init__

    def sync_init(self, *a, **k):
        if k.get("base_url") is None and "app" not in k:  # leave TestClient alone
            k["transport"] = transport
        orig_sync(self, *a, **k)

    def async_init(self, *a, **k):
        k["transport"] = transport
        orig_async(self, *a, **k)

    monkeypatch.setattr(httpx.Client, "__init__", sync_init)
    monkeypatch.setattr(httpx.AsyncClient, "__init__", async_init)
    return state


@pytest.fixture
def private_tmp(tmp_path, monkeypatch):
    tdir = tmp_path / "systmp"
    tdir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tdir))
    return tdir


# --- ISBN (B27) ------------------------------------------------------------


def test_cli_import_isbn_creates_canonical_book_once(tmp_path, mock_http):
    mock_http["handler"] = lambda request: httpx.Response(200, json=GB)
    lib = tmp_path / "lib"
    Library.open(lib).close()

    r = runner.invoke(app, ["import", "isbn", ISBN, str(lib)])
    assert r.exit_code == 0, r.output
    assert _rows(lib, "SELECT unique_id, title FROM books") == [
        ("isbn_9780306406157", "Synthetic ISBN Book")]
    assert _rows(lib, "SELECT scheme, value FROM identifiers") == [("isbn", "9780306406157")]
    l2 = Library.open(lib)
    try:
        assert [b.title for b in l2.search("Synthetic")] == ["Synthetic ISBN Book"]
    finally:
        l2.close()

    calls = len(mock_http["requests"])
    r = runner.invoke(app, ["import", "isbn", "0306406152", str(lib)])  # ISBN-10 form
    assert r.exit_code == 0, r.output
    assert "Already in library" in r.output
    assert len(mock_http["requests"]) == calls  # no lookup for a known ISBN
    assert _rows(lib, "SELECT COUNT(*) FROM books") == [(1,)]


def test_cli_import_isbn_rejects_bad_isbn(tmp_path):
    lib = tmp_path / "lib"
    Library.open(lib).close()
    r = runner.invoke(app, ["import", "isbn", "12345", str(lib)])
    assert r.exit_code == 1 and "Invalid ISBN" in r.output


def test_rest_isbn_is_idempotent_and_keeps_legacy_ids(tmp_path, mock_http):
    from fastapi.testclient import TestClient
    from book_memex import server
    from book_memex.db.models import Book, Identifier

    mock_http["handler"] = lambda request: httpx.Response(200, json=GB)
    lib = Library.open(tmp_path / "lib")
    try:
        # A book minted by the old REST path: md5 id plus an isbn identifier.
        legacy = Book(unique_id="d937607da88fbb9fa6efbced579860cd", title="Legacy")
        legacy.identifiers.append(Identifier(scheme="isbn", value="9780306406157"))
        lib.session.add(legacy)
        lib.session.commit()

        server.set_library(lib)
        client = TestClient(server.app)
        r1 = client.post("/api/books/import/isbn", json={"isbn": ISBN})
        r2 = client.post("/api/books/import/isbn", json={"isbn": ISBN})
        assert r1.status_code == r2.status_code == 200
        assert r1.json()["id"] == r2.json()["id"] == legacy.id
        assert lib.session.query(Book).count() == 1
        assert legacy.unique_id == "d937607da88fbb9fa6efbced579860cd"
        assert mock_http["requests"] == []

        r3 = client.post("/api/books/import/isbn", json={"isbn": "9780134685991"})
        assert r3.status_code == 200, r3.text
        new = lib.session.get(Book, r3.json()["id"])
        assert new.unique_id == "isbn_9780134685991"

        assert client.post("/api/books/import/isbn", json={"isbn": "123"}).status_code == 400
        mock_http["handler"] = lambda request: httpx.Response(200, json={"totalItems": 0})
        assert client.post("/api/books/import/isbn",
                           json={"isbn": "9781234567897"}).status_code == 404
    finally:
        lib.close()


def test_parse_lookup_responses():
    assert remote_import.parse_google_books({"totalItems": 0}) is None
    meta = remote_import.parse_open_library(
        {"ISBN:9780306406157": {"title": "T", "authors": [{"name": "A"}],
                                "publishers": [{"name": "P"}]}},
        "9780306406157",
    )
    assert meta["creators"] == ["A"] and meta["publisher"] == "P"
    assert remote_import.isbn_to_13("0306406152") == "9780306406157"


# --- URL downloads (B25) ----------------------------------------------------


def test_cli_import_url_streams_names_and_cleans_up(tmp_path, mock_http, private_tmp):
    mock_http["handler"] = lambda request: httpx.Response(
        200,
        content=b"synthetic downloaded text",
        headers={"content-type": "text/plain",
                 "content-disposition": 'attachment; filename="../../Field Guide.txt"'},
    )
    lib = tmp_path / "lib"
    Library.open(lib).close()
    r = runner.invoke(app, ["import", "url", "https://example.invalid/dl?id=1", str(lib),
                            "--no-text", "--no-cover"])
    assert r.exit_code == 0, r.output
    assert _rows(lib, "SELECT title FROM books") == [("Field Guide",)]
    assert list(private_tmp.iterdir()) == []


def test_cli_import_url_size_cap(tmp_path, mock_http, private_tmp, monkeypatch):
    monkeypatch.setattr(remote_import, "MAX_DOWNLOAD_BYTES", 10)
    mock_http["handler"] = lambda request: httpx.Response(
        200, content=b"x" * 100, headers={"content-type": "application/pdf"})
    lib = tmp_path / "lib"
    Library.open(lib).close()
    with tempfile.TemporaryDirectory(dir=tmp_path) as d:
        with httpx.Client() as client:
            with pytest.raises(remote_import.RemoteImportError):
                remote_import.download("https://example.invalid/b.pdf", Path(d),
                                       client=client, max_bytes=10)
    r = runner.invoke(app, ["import", "url", "https://example.invalid/b.pdf", str(lib)])
    assert r.exit_code == 1
    assert "exceeds" in r.output
    assert _rows(lib, "SELECT COUNT(*) FROM books") == [(0,)]
    assert list(private_tmp.iterdir()) == []


def test_rest_import_url_unsupported_type_is_400(tmp_path, mock_http, private_tmp):
    from fastapi.testclient import TestClient
    from book_memex import server

    mock_http["handler"] = lambda request: httpx.Response(
        200, content=b"<html></html>", headers={"content-type": "text/html"})
    lib = Library.open(tmp_path / "lib")
    try:
        server.set_library(lib)
        r = TestClient(server.app).post("/api/books/import/url",
                                        json={"url": "https://example.invalid/page"})
        assert r.status_code == 400
        assert "Unsupported file type" in r.json()["detail"]
    finally:
        lib.close()
    assert list(private_tmp.iterdir()) == []


@pytest.mark.parametrize(
    "raw,expected",
    [("../../etc/passwd", "passwd"), ("a\\b\\c.epub", "c.epub"), ("", "downloaded_book"),
     ("...", "downloaded_book"), ("bad\x00name.pdf", "badname.pdf")],
)
def test_safe_filename(raw, expected):
    assert remote_import.safe_filename(raw) == expected


def test_pick_filename_uses_content_type_and_default():
    assert remote_import.pick_filename("https://x/dl", {"content-type": "application/pdf"}) == "dl.pdf"
    assert remote_import.pick_filename("https://x/", {}, default_ext=".epub") == "downloaded_book.epub"
    with pytest.raises(remote_import.RemoteImportError):
        remote_import.pick_filename("https://x/page.html", {"content-type": "text/html"})


# --- OPDS titles (B28) ------------------------------------------------------


def test_find_child_keeps_leaf_elements():
    entry = ET.fromstring(
        '<entry xmlns="http://www.w3.org/2005/Atom"><title>Leaf Title</title></entry>')
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    el = remote_import.find_child(entry, "atom:title", "title", ns=ns)
    assert el is not None and el.text == "Leaf Title"
    assert remote_import.find_child(entry, "atom:missing", ns=ns) is None


def test_rest_opds_reports_feed_title(tmp_path, mock_http):
    from fastapi.testclient import TestClient
    from book_memex import server

    feed = (b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Named Entry</title>'
            b'</entry></feed>')
    mock_http["handler"] = lambda request: httpx.Response(200, content=feed)
    lib = Library.open(tmp_path / "lib")
    try:
        server.set_library(lib)
        r = TestClient(server.app).post("/api/books/import/opds",
                                        json={"opds_url": "https://example.invalid/opds"})
        assert r.status_code == 200, r.text
        assert r.json()["errors"] == ["No download link found for: Named Entry"]
    finally:
        lib.close()


# --- Remote OPDS feeds: no DTD, size cap (Wave 2 followup) -----------------

LAUGHS = (b'<?xml version="1.0"?>\n<!DOCTYPE feed [\n<!ENTITY a "aaaaaaaaaa">\n'
          b'<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">\n'
          b'<!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;">\n]>\n'
          b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>&c;</title></entry></feed>')
EXTERNAL = (b'<?xml version="1.0"?>\n<!DOCTYPE feed SYSTEM "http://example.invalid/feed.dtd">\n'
            b'<feed xmlns="http://www.w3.org/2005/Atom"/>')
PLAIN = b'<feed xmlns="http://www.w3.org/2005/Atom"><title>ok</title></feed>'


@pytest.mark.parametrize("doc", [LAUGHS, EXTERNAL])
def test_parse_feed_refuses_any_dtd(doc):
    with pytest.raises(remote_import.UnsafeFeedError, match="DTD"):
        remote_import.parse_feed(doc)
    # Callers that catch ParseError for malformed feeds catch this too.
    assert issubclass(remote_import.UnsafeFeedError, ET.ParseError)


def test_parse_feed_accepts_plain_feeds_and_reports_malformed():
    root = remote_import.parse_feed(PLAIN)
    assert root.find("{http://www.w3.org/2005/Atom}title").text == "ok"
    with pytest.raises(ET.ParseError):
        remote_import.parse_feed(b"<feed><unclosed></feed>")


def test_parse_and_fetch_feed_size_cap(mock_http, monkeypatch):
    monkeypatch.setattr(remote_import, "MAX_FEED_BYTES", 64)
    with pytest.raises(remote_import.UnsafeFeedError, match="limit"):
        remote_import.parse_feed(b" " * 65 + PLAIN)
    mock_http["handler"] = lambda request: httpx.Response(200, content=b"x" * 5000)
    with httpx.Client() as client:
        with pytest.raises(remote_import.UnsafeFeedError, match="limit"):
            remote_import.fetch_feed("https://example.invalid/opds", client=client, max_bytes=1024)


def test_rest_opds_refuses_dtd_feed(tmp_path, mock_http):
    from fastapi.testclient import TestClient
    from book_memex import server

    mock_http["handler"] = lambda request: httpx.Response(200, content=LAUGHS)
    lib = Library.open(tmp_path / "lib")
    try:
        server.set_library(lib)
        r = TestClient(server.app).post("/api/books/import/opds",
                                        json={"opds_url": "https://example.invalid/opds"})
    finally:
        lib.close()
    assert r.status_code == 400
    assert "DTD" in r.json()["detail"]
    assert [str(q.url) for q in mock_http["requests"]] == ["https://example.invalid/opds"]


def test_cli_opds_refuses_dtd_feed(tmp_path, mock_http):
    lib_path = tmp_path / "lib"
    Library.open(lib_path).close()
    mock_http["handler"] = lambda request: httpx.Response(200, content=EXTERNAL)
    r = runner.invoke(app, ["import", "opds", "https://example.invalid/opds", str(lib_path)])
    assert r.exit_code == 1
    assert "DTD" in r.output
    # Only the feed was requested: the external DTD was never fetched.
    assert [str(q.url) for q in mock_http["requests"]] == ["https://example.invalid/opds"]
