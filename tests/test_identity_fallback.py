"""Path-derived metadata no longer merges distinct books (audit book-B-M1, B22).

Forward only: new imports get a file-name title and, when nothing names the
book, a content-derived id. Existing ids are never rewritten; `lib check
--identity` reports books that look merged.
"""

import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from book_memex.cli import app
from book_memex.extract_metadata import (
    apply_metadata_overrides,
    extract_metadata,
    extract_metadata_from_path,
)
from book_memex.ident import IDENTITY_HASH_KEY, compute_unique_id
from book_memex.library_db import Library

runner = CliRunner()


def _rows(lib_path, sql):
    conn = sqlite3.connect(lib_path / "library.db")
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_path_fallback_never_uses_directories(tmp_path):
    f = tmp_path / "home" / "Shelf" / "Some Book.txt"
    f.parent.mkdir(parents=True)
    f.write_text("x")
    meta = extract_metadata_from_path(str(f))
    assert meta["title"] == "Some Book"
    assert meta["creators"] == []
    assert meta["language"] is None and meta["date"] is None


def test_untitled_files_get_content_ids(tmp_path):
    shelf = tmp_path / "Shelf"
    shelf.mkdir()
    (shelf / "a.txt").write_text("first synthetic text")
    (shelf / "b.txt").write_text("second synthetic text")
    ma = extract_metadata(str(shelf / "a.txt"))
    mb = extract_metadata(str(shelf / "b.txt"))
    assert ma["title"] == "a" and ma["creators"] == []
    ida, idb = compute_unique_id(ma), compute_unique_id(mb)
    assert ida.startswith("sha256_") and idb.startswith("sha256_")
    assert ida != idb


def test_naming_a_book_drops_the_content_id(tmp_path):
    f = tmp_path / "x.txt"
    f.write_text("x")
    meta = extract_metadata(str(f))
    assert IDENTITY_HASH_KEY in meta
    apply_metadata_overrides(meta, title="Real Title", creators=["Real Author"])
    assert IDENTITY_HASH_KEY not in meta
    assert compute_unique_id(meta) == compute_unique_id(
        {"title": "Real Title", "creators": ["Real Author"]}
    )


def test_isbn_still_wins(tmp_path):
    meta = {IDENTITY_HASH_KEY: "ab" * 32, "identifiers": {"isbn": "978-0-306-40615-7"}}
    assert compute_unique_id(meta) == "isbn_9780306406157"


def test_import_folder_keeps_untitled_files_apart(tmp_path):
    shelf = tmp_path / "Shelf"
    shelf.mkdir()
    (shelf / "notes one.txt").write_text("first synthetic text")
    (shelf / "notes two.txt").write_text("second synthetic text")
    lib = tmp_path / "lib"
    Library.open(lib).close()
    r = runner.invoke(app, ["import", "folder", str(shelf), str(lib), "--no-text",
                            "--no-cover", "--extensions", "txt"])
    assert r.exit_code == 0, r.output
    rows = sorted(_rows(lib, "SELECT title, unique_id FROM books"))
    assert [t for t, _ in rows] == ["notes one", "notes two"]
    assert all(uid.startswith("sha256_") for _, uid in rows)
    assert _rows(lib, "SELECT COUNT(*) FROM authors") == [(0,)]


def test_uploads_keep_their_names_and_stay_apart(tmp_path):
    from fastapi.testclient import TestClient
    from book_memex import server

    lib = Library.open(tmp_path / "lib")
    try:
        server.set_library(lib)
        client = TestClient(server.app)
        ids = []
        for name, body in (("Field Notes.txt", b"first"), ("Other Notes.txt", b"second")):
            r = client.post(
                "/api/books/import",
                files={"file": (name, body, "text/plain")},
                data={"extract_text": "false", "extract_cover": "false"},
            )
            assert r.status_code == 200, r.text
            ids.append(r.json()["id"])
            assert r.json()["title"] == Path(name).stem
        assert len(set(ids)) == 2
    finally:
        lib.close()


def test_lib_check_identity_accepts_content_ids_and_reports_merges(tmp_path):
    lib_path = tmp_path / "lib"
    lib = Library.open(lib_path)
    try:
        f = tmp_path / "untitled.txt"
        f.write_text("synthetic")
        lib.add_book(f, extract_metadata(str(f)), extract_text=False, extract_cover=False)
        # A book merged under the old heuristic: two unrelated txt files on
        # one legacy md5 id. It must be reported and left untouched.
        legacy_meta = {"title": "Shelf", "creators": ["home"]}
        for i in range(2):
            g = tmp_path / f"legacy{i}.txt"
            g.write_text(f"legacy synthetic {i}")
            lib.add_book(g, dict(legacy_meta), extract_text=False, extract_cover=False)
    finally:
        lib.close()
    before = _rows(lib_path, "SELECT id, unique_id FROM books ORDER BY id")

    r = runner.invoke(app, ["lib", "check", str(lib_path), "--identity"])
    assert r.exit_code == 0, r.output
    assert "All book unique_ids match" in r.output
    assert "may be distinct books merged" in r.output
    assert "Shelf: 2 files (txt repeated)" in r.output
    assert _rows(lib_path, "SELECT id, unique_id FROM books ORDER BY id") == before


def test_lib_check_identity_reports_path_derived_metadata(tmp_path):
    """Review R5: the old heuristic also merged untitled files of different
    formats. Such a book has no repeated format, but its author ("home") or
    title ("tmp") came from a file path, and that is reported."""
    lib_path = tmp_path / "lib"
    lib = Library.open(lib_path)
    try:
        # Legacy merge across formats: one pdf and one epub on one md5 id.
        for name in ("a.pdf", "b.epub"):
            g = tmp_path / name
            g.write_bytes(b"legacy synthetic " + name.encode())
            lib.add_book(g, {"title": "Shelf", "creators": ["home"]},
                         extract_text=False, extract_cover=False)
        # Legacy untitled upload saved under /tmp.
        u = tmp_path / "upload.txt"
        u.write_text("legacy upload")
        lib.add_book(u, {"title": "tmp", "creators": ["tmp"]},
                     extract_text=False, extract_cover=False)
        # A normal book is not reported.
        n = tmp_path / "normal.txt"
        n.write_text("normal")
        lib.add_book(n, {"title": "Home Fires", "creators": ["Real Author"]},
                     extract_text=False, extract_cover=False)
    finally:
        lib.close()
    before = _rows(lib_path, "SELECT id, unique_id, title FROM books ORDER BY id")

    r = runner.invoke(app, ["lib", "check", str(lib_path), "--identity"])
    assert r.exit_code == 0, r.output
    out = " ".join(r.output.split())
    assert "No book has two files of the same format" in out
    assert "2 book(s) carry an author or title taken from a file path" in out
    assert "Shelf: 2 file(s) (epub, pdf); author 'home'" in out
    assert "tmp: 1 file(s) (txt); author 'tmp', title 'tmp'" in out
    assert "Home Fires" not in out
    assert _rows(lib_path, "SELECT id, unique_id, title FROM books ORDER BY id") == before


def test_pdf_metadata_does_not_store_source_path(tmp_path):
    pypdf = pytest.importorskip("pypdf")
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=72, height=72)
    pdf = tmp_path / "private-dir" / "scan.pdf"
    pdf.parent.mkdir()
    with open(pdf, "wb") as fh:
        writer.write(fh)
    meta = extract_metadata(str(pdf))
    assert meta["title"] == "scan"
    assert meta["language"] is None
    assert "private-dir" not in repr(meta.get("identifiers"))
    assert compute_unique_id(meta).startswith("sha256_")
