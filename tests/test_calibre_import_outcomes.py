"""Calibre imports count what each entry's import did (closure 2026-12-18).

New book, added format, duplicate or a file of an archived book, in the
library API, REST and the CLI, like folder imports. A Calibre entry's
outcome is its most significant format's, no longer its last one's. An OPF
without an identifier (or with a single one) no longer fails the import.
Synthetic data only.
"""
from __future__ import annotations

import shutil
from pathlib import Path

from typer.testing import CliRunner

from book_memex.cli import app
from book_memex.db.models import Book
from book_memex.library_db import Library

runner = CliRunner()


def _opf(title: str, extra: str = "") -> str:
    return f"""<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"
            xmlns:opf="http://www.idpf.org/2007/opf">
    <dc:title>{title}</dc:title>
    <dc:creator>Calibre Author</dc:creator>
    <dc:language>en</dc:language>{extra}
  </metadata>
</package>"""


def _epub(path, title: str):
    """A one-chapter EPUB (distinct bytes per title); no reportlab needed."""
    from ebooklib import epub

    book = epub.EpubBook()
    book.set_identifier(f"closure-{title}")
    book.set_title(title)
    book.set_language("en")
    chapter = epub.EpubHtml(title="One", file_name="one.xhtml", lang="en")
    chapter.set_content(
        f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>{title}</title></head>'
        f"<body><p>{title} body text.</p></body></html>"
    )
    book.add_item(chapter)
    book.toc = (chapter,)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav", chapter]
    epub.write_epub(str(path), book)
    return path


def _calibre_entry(root, name, title, files, extra: str = ""):
    entry = root / name
    entry.mkdir(parents=True)
    (entry / "metadata.opf").write_text(_opf(title, extra))
    for f in files:
        shutil.copy(f, entry / f.name)
    return entry


# ---------------------------------------------------------------------------
# Calibre outcomes
# ---------------------------------------------------------------------------

def test_calibre_entry_outcome_is_the_most_significant_format(tmp_path, sample_epub):
    """A new book whose second format is already in the library is an
    import: each format's import used to overwrite the outcome, so the
    entry was counted by its last file (here a duplicate)."""
    lib = Library.open(tmp_path / "lib")
    try:
        # Calibre globs *.pdf, then *.epub, then *.mobi: the .mobi is last.
        known = shutil.copy(_epub(tmp_path / "k.epub", "Known Elsewhere"), tmp_path / "known.mobi")
        lib.add_book(Path(known), metadata={"title": "Elsewhere"}, extract_text=False,
                     extract_cover=False)
        root = tmp_path / "calibre"
        entry = _calibre_entry(root, "Entry", "Calibre Book", [sample_epub, Path(known)])
        book = lib.add_calibre_book(entry / "metadata.opf")
        assert book is not None and book.title == "Calibre Book"
        assert lib.last_import_outcome.value == "imported"
    finally:
        lib.close()


def test_calibre_library_counts_duplicates_and_archived(tmp_path, sample_epub):
    from book_memex.calibre_import import import_calibre_library

    root = tmp_path / "calibre"
    _calibre_entry(root, "A", "Book A", [sample_epub])
    _calibre_entry(root, "B", "Book B", [_epub(tmp_path / "b.epub", "Book B text")])
    lib = Library.open(tmp_path / "lib")
    try:
        first = import_calibre_library(root, lib)
        assert (first["imported"], first["duplicates"], first["archived"], first["failed"]) == (2, 0, 0, 0)

        b = lib.session.query(Book).filter_by(title="Book B").one()
        lib.delete_book(b.id)  # archive
        again = import_calibre_library(root, lib)
        assert (again["imported"], again["duplicates"], again["archived"]) == (0, 1, 1)
    finally:
        lib.close()


def test_rest_calibre_import_reports_outcomes(tmp_path, sample_epub):
    from fastapi.testclient import TestClient

    from book_memex import server

    root = tmp_path / "calibre"
    _calibre_entry(root, "A", "Book A", [sample_epub])
    (root / "metadata.db").write_bytes(b"")  # the REST route checks for it
    lib = Library.open(tmp_path / "lib")
    try:
        server.set_library(lib)
        client = TestClient(server.app)
        body = {"calibre_path": str(root)}
        first = client.post("/api/books/import/calibre", json=body).json()
        second = client.post("/api/books/import/calibre", json=body).json()
    finally:
        lib.close()
    assert (first["imported"], first["duplicates"]) == (1, 0)
    assert (second["imported"], second["duplicates"], second["archived"]) == (0, 1, 0)


def test_cli_calibre_import_reports_duplicates(tmp_path, sample_epub):
    root = tmp_path / "calibre"
    _calibre_entry(root, "A", "Book A", [sample_epub])
    lib_dir = tmp_path / "lib"
    Library.open(lib_dir).close()
    r = runner.invoke(app, ["import", "calibre", str(root), str(lib_dir)])
    assert r.exit_code == 0, r.output
    assert "Successfully imported: 1" in r.output
    r = runner.invoke(app, ["import", "calibre", str(root), str(lib_dir)])
    assert r.exit_code == 0, r.output
    assert "Successfully imported: 0" in r.output
    assert "Already in the library: 1" in r.output


# ---------------------------------------------------------------------------
# OPF identifiers (review F2)
# ---------------------------------------------------------------------------

def test_opf_with_a_single_identifier_imports_it(tmp_path, sample_epub):
    """One <dc:identifier> parses to a dict, not a list. That branch wrote
    into None (TypeError) and failed the whole Calibre entry."""
    from book_memex.calibre_import import import_calibre_library
    from book_memex.db.models import Identifier

    root = tmp_path / "calibre"
    _calibre_entry(
        root, "A", "Single Id", [sample_epub],
        extra='\n    <dc:identifier opf:scheme="ISBN">9780000000001</dc:identifier>',
    )
    lib = Library.open(tmp_path / "lib")
    try:
        result = import_calibre_library(root, lib)
        assert (result["imported"], result["failed"]) == (1, 0)
        book = lib.session.query(Book).filter_by(title="Single Id").one()
        rows = lib.session.query(Identifier).filter_by(book_id=book.id).all()
        assert [(r.scheme, r.value) for r in rows] == [("ISBN", "9780000000001")]
    finally:
        lib.close()


def test_opf_with_a_single_empty_identifier_imports_without_it(tmp_path, sample_epub):
    from book_memex.calibre_import import import_calibre_library
    from book_memex.db.models import Identifier

    root = tmp_path / "calibre"
    _calibre_entry(
        root, "A", "Empty Id", [sample_epub],
        extra='\n    <dc:identifier opf:scheme="ISBN"></dc:identifier>',
    )
    lib = Library.open(tmp_path / "lib")
    try:
        result = import_calibre_library(root, lib)
        assert (result["imported"], result["failed"]) == (1, 0)
        book = lib.session.query(Book).filter_by(title="Empty Id").one()
        assert lib.session.query(Identifier).filter_by(book_id=book.id).count() == 0
    finally:
        lib.close()
