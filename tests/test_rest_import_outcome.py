"""The REST imports say what they did, like the CLI (Wave 1 followup).

``Library.add_book`` returns the existing book for a duplicate, so
`POST /api/books/import` answered with a book for a file already in the
library, and the folder and OPDS imports counted duplicates as imported.
Synthetic data only.
"""

from datetime import datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from book_memex import server
from book_memex.db.models import Book
from book_memex.library_db import Library


@pytest.fixture
def client(tmp_path):
    lib = Library.open(tmp_path / "lib")
    server.set_library(lib)
    try:
        yield TestClient(server.app), lib
    finally:
        lib.close()


def _upload(client, name, data):
    return client.post("/api/books/import", files={"file": (name, data, "text/plain")},
                       data={"extract_text": "false", "extract_cover": "false"})


def test_upload_reports_outcome(client):
    c, lib = client
    first = _upload(c, "one.txt", b"synthetic one")
    assert first.status_code == 200, first.text
    assert first.json()["import_outcome"] == "imported"
    again = _upload(c, "one.txt", b"synthetic one")
    assert again.json()["import_outcome"] == "duplicate"
    assert again.json()["id"] == first.json()["id"]

    book = lib.session.get(Book, first.json()["id"])
    book.archived_at = datetime(2026, 1, 1)
    lib.session.commit()
    archived = _upload(c, "one.txt", b"synthetic one")
    assert archived.json()["import_outcome"] == "archived_duplicate"


def test_folder_import_counts_duplicates(client, tmp_path):
    c, _lib = client
    folder = tmp_path / "incoming"
    folder.mkdir()
    (folder / "a.txt").write_text("synthetic a")
    (folder / "b.txt").write_text("synthetic b")
    body = {"folder_path": str(folder), "extensions": "txt", "extract_text": False,
            "extract_cover": False}
    first = c.post("/api/books/import/folder", json=body).json()
    assert (first["imported"], first["duplicates"], first["failed"]) == (2, 0, 0)
    second = c.post("/api/books/import/folder", json=body).json()
    assert (second["imported"], second["duplicates"], second["failed"]) == (0, 2, 0)
    assert {b["import_outcome"] for b in second["books"]} == {"duplicate"}


def test_url_import_reports_outcome(client, monkeypatch):
    c, _lib = client
    transport = httpx.MockTransport(lambda request: httpx.Response(
        200, content=b"synthetic url book", headers={"content-type": "text/plain"}))
    orig = httpx.AsyncClient.__init__

    def init(self, *a, **k):
        k["transport"] = transport
        orig(self, *a, **k)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", init)
    body = {"url": "https://example.invalid/book.txt", "extract_text": False,
            "extract_cover": False}
    assert c.post("/api/books/import/url", json=body).json()["import_outcome"] == "imported"
    assert c.post("/api/books/import/url", json=body).json()["import_outcome"] == "duplicate"
