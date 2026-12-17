"""`book-memex import add` says what the import did (audit 2026-12-17, book-A-B20).

``Library.add_book`` returns the existing book for a duplicate, so the CLI
used to print "Imported" for a file that was already in the library, and
for a file of a soft-deleted book (which stays archived).
"""
from typer.testing import CliRunner

from book_memex.cli import app
from book_memex.db.models import Book
from book_memex.library_db import Library


def _import(lib_dir, path):
    return CliRunner().invoke(
        app,
        ["import", "add", str(path), str(lib_dir), "--no-text", "--no-cover"],
    )


def _only_book_id(lib_dir):
    lib = Library.open(lib_dir)
    try:
        (book_id,) = [b.id for b in lib.session.query(Book).all()]
        return book_id
    finally:
        lib.close()


def test_first_import_reports_imported(tmp_path, sample_epub):
    lib_dir = tmp_path / "lib"
    Library.open(lib_dir).close()

    result = _import(lib_dir, sample_epub)

    assert result.exit_code == 0, result.output
    assert "Imported:" in result.stdout


def test_reimport_reports_duplicate(tmp_path, sample_epub):
    lib_dir = tmp_path / "lib"
    Library.open(lib_dir).close()
    assert _import(lib_dir, sample_epub).exit_code == 0

    result = _import(lib_dir, sample_epub)

    assert result.exit_code == 0, result.output
    assert "Already in the library" in result.stdout
    assert "Imported:" not in result.stdout


def test_reimport_of_soft_deleted_book_reports_archived(tmp_path, sample_epub):
    lib_dir = tmp_path / "lib"
    Library.open(lib_dir).close()
    assert _import(lib_dir, sample_epub).exit_code == 0
    book_id = _only_book_id(lib_dir)
    lib = Library.open(lib_dir)
    lib.delete_book(book_id)  # soft delete
    lib.close()

    result = _import(lib_dir, sample_epub)

    assert result.exit_code == 0, result.output
    assert "Book is archived" in result.stdout
    assert "Imported:" not in result.stdout
    assert f"ID: {book_id}" in result.stdout

    # The import did not silently restore the book.
    lib = Library.open(lib_dir)
    try:
        assert lib.get_book(book_id, include_archived=True).archived_at is not None
    finally:
        lib.close()
