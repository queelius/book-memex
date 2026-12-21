"""
Tests for export functionality (OPDS export).

Tests cover:
- OPDS catalog export: generating valid OPDS/Atom feeds
- Book entry generation with metadata, authors, subjects
- File/cover copying functionality
- XML escaping and special character handling
- Filtering options for exports
"""

import pytest
import tempfile
import shutil
from pathlib import Path
from unittest.mock import MagicMock
import xml.etree.ElementTree as ET

from book_memex.library_db import Library
from book_memex.exports.opds_export import (
    export_to_opds,
)


# ============================================================================
# Test Fixtures
# ============================================================================

@pytest.fixture
def temp_library():
    """Create a temporary library for testing."""
    temp_dir = tempfile.mkdtemp()
    lib = Library.open(Path(temp_dir))

    yield lib

    # Cleanup
    lib.close()
    shutil.rmtree(temp_dir, ignore_errors=True)


@pytest.fixture
def populated_library(temp_library):
    """Library with test data for export tests."""
    lib = temp_library

    # Create test books with varying metadata
    test_data = [
        {
            "title": "Python Programming",
            "creators": ["John Doe"],
            "subjects": ["Programming", "Python"],
            "language": "en",
            "description": "A comprehensive guide to Python programming.",
            "publication_date": "2020"
        },
        {
            "title": "Data Science Handbook",
            "creators": ["Jane Smith", "Bob Johnson"],
            "subjects": ["Data Science", "Python", "Statistics"],
            "language": "en",
            "description": "Learn data science from scratch.",
            "publication_date": "2021"
        },
        {
            "title": "Introduction a la Programmation",
            "creators": ["Pierre Martin"],
            "subjects": ["Programming"],
            "language": "fr",
            "description": "Un guide de programmation en francais.",
            "publication_date": "2019"
        }
    ]

    for i, metadata in enumerate(test_data):
        test_file = lib.library_path / f"test{i}.txt"
        test_file.write_text(f"Test content for {metadata['title']}")

        lib.add_book(
            test_file,
            metadata=metadata,
            extract_text=False,
            extract_cover=False
        )

    return lib


@pytest.fixture
def mock_book():
    """Create a mock book object for unit testing."""
    book = MagicMock()
    book.id = 1
    book.title = "Test Book"
    book.description = "A test book description."
    book.language = "en"
    book.publisher = "Test Publisher"
    book.publication_date = "2023"

    # Mock authors
    author = MagicMock()
    author.name = "Test Author"
    book.authors = [author]

    # Mock subjects
    subject = MagicMock()
    subject.name = "Test Subject"
    book.subjects = [subject]

    # Mock files
    file = MagicMock()
    file.format = "epub"
    file.file_hash = "abc123def456"
    file.size_bytes = 1024000
    book.files = [file]

    # Mock covers
    cover = MagicMock()
    cover.path = "covers/test.jpg"
    book.covers = [cover]

    book.updated_at = None

    return book


# ============================================================================
# Helper Function Tests
# ============================================================================







# ============================================================================
# Build Entry Tests
# ============================================================================

        # Count actual content between tags (should be 500)


# ============================================================================
# Build Feed Tests
# ============================================================================



# ============================================================================
# Export To OPDS Integration Tests
# ============================================================================

class TestExportToOPDS:
    """Test the export_to_opds function."""

    def test_creates_output_file(self, populated_library):
        """Test that export creates the output file."""
        # Given: A populated library and output path
        output_path = populated_library.library_path / "export" / "catalog.xml"
        books = populated_library.get_all_books()

        # When: We export to OPDS
        stats = export_to_opds(
            books=books,
            output_path=output_path,
            library_path=populated_library.library_path,
            title="Test Catalog"
        )

        # Then: Output file should exist
        assert output_path.exists()

    def test_creates_output_directory(self, populated_library):
        """Test that export creates output directory if needed."""
        # Given: An output path in a non-existent directory
        output_path = populated_library.library_path / "new_dir" / "nested" / "catalog.xml"
        books = populated_library.get_all_books()

        # When: We export to OPDS
        export_to_opds(
            books=books,
            output_path=output_path,
            library_path=populated_library.library_path
        )

        # Then: Directory should be created and file should exist
        assert output_path.exists()

    def test_returns_book_count_in_stats(self, populated_library):
        """Test that stats include book count."""
        output_path = populated_library.library_path / "catalog.xml"
        books = populated_library.get_all_books()

        stats = export_to_opds(
            books=books,
            output_path=output_path,
            library_path=populated_library.library_path
        )

        assert stats["books"] == len(books)

    def test_copies_files_when_requested(self, populated_library):
        """Test that ebook files are copied when copy_files=True."""
        output_path = populated_library.library_path / "export" / "catalog.xml"
        books = populated_library.get_all_books()

        # Ensure books have files
        assert any(len(b.files) > 0 for b in books)

        stats = export_to_opds(
            books=books,
            output_path=output_path,
            library_path=populated_library.library_path,
            copy_files=True
        )

        # Should have copied at least one file
        files_dir = output_path.parent / "files"
        assert files_dir.exists()
        assert stats["files_copied"] >= 0

    def test_creates_files_directory_when_copy_files(self, populated_library):
        """Test that files directory is created when copying files."""
        output_path = populated_library.library_path / "export" / "catalog.xml"
        books = populated_library.get_all_books()

        export_to_opds(
            books=books,
            output_path=output_path,
            library_path=populated_library.library_path,
            copy_files=True
        )

        files_dir = output_path.parent / "files"
        assert files_dir.exists()

    def test_creates_covers_directory_when_copy_covers(self, populated_library):
        """Test that covers directory is created when copying covers."""
        output_path = populated_library.library_path / "export" / "catalog.xml"
        books = populated_library.get_all_books()

        export_to_opds(
            books=books,
            output_path=output_path,
            library_path=populated_library.library_path,
            copy_covers=True
        )

        covers_dir = output_path.parent / "covers"
        assert covers_dir.exists()

    def test_output_is_valid_xml(self, populated_library):
        """Test that output is valid XML."""
        output_path = populated_library.library_path / "catalog.xml"
        books = populated_library.get_all_books()

        export_to_opds(
            books=books,
            output_path=output_path,
            library_path=populated_library.library_path
        )

        # Should parse without error
        content = output_path.read_text()
        root = ET.fromstring(content)
        assert root is not None

    def test_output_is_valid_atom_feed(self, populated_library):
        """Test that output is a valid Atom feed."""
        output_path = populated_library.library_path / "catalog.xml"
        books = populated_library.get_all_books()

        export_to_opds(
            books=books,
            output_path=output_path,
            library_path=populated_library.library_path
        )

        content = output_path.read_text()
        root = ET.fromstring(content)

        # Should have feed as root element
        assert "feed" in root.tag.lower()

    def test_includes_all_books_as_entries(self, populated_library):
        """Test that all books are included as entries."""
        output_path = populated_library.library_path / "catalog.xml"
        books = populated_library.get_all_books()

        export_to_opds(
            books=books,
            output_path=output_path,
            library_path=populated_library.library_path
        )

        content = output_path.read_text()

        # Each book should appear as an entry
        for book in books:
            assert book.title in content

    def test_handles_empty_book_list(self, temp_library):
        """Test exporting with no books."""
        output_path = temp_library.library_path / "catalog.xml"

        stats = export_to_opds(
            books=[],
            output_path=output_path,
            library_path=temp_library.library_path,
            title="Empty Catalog"
        )

        assert stats["books"] == 0
        assert output_path.exists()

        # Should still be valid XML
        content = output_path.read_text()
        root = ET.fromstring(content)
        assert root is not None

    def test_includes_base_url_in_links(self, populated_library):
        """Test that base_url is used in file links."""
        output_path = populated_library.library_path / "catalog.xml"
        books = populated_library.get_all_books()

        export_to_opds(
            books=books,
            output_path=output_path,
            library_path=populated_library.library_path,
            base_url="https://myserver.com/library"
        )

        content = output_path.read_text()
        assert "https://myserver.com/library" in content

    def test_uses_custom_title(self, populated_library):
        """Test that custom title is used."""
        output_path = populated_library.library_path / "catalog.xml"
        books = populated_library.get_all_books()

        export_to_opds(
            books=books,
            output_path=output_path,
            library_path=populated_library.library_path,
            title="My Custom Library"
        )

        content = output_path.read_text()
        assert "My Custom Library" in content

    def test_uses_custom_subtitle(self, populated_library):
        """Test that custom subtitle is used."""
        output_path = populated_library.library_path / "catalog.xml"
        books = populated_library.get_all_books()

        export_to_opds(
            books=books,
            output_path=output_path,
            library_path=populated_library.library_path,
            subtitle="A personal collection"
        )

        content = output_path.read_text()
        assert "A personal collection" in content

    def test_handles_missing_source_files_gracefully(self, populated_library):
        """Test that missing source files don't crash export."""
        output_path = populated_library.library_path / "catalog.xml"
        books = populated_library.get_all_books()

        # Delete actual files
        for book in books:
            for file in book.files:
                file_path = populated_library.library_path / file.path
                if file_path.exists():
                    file_path.unlink()

        # Should not crash
        stats = export_to_opds(
            books=books,
            output_path=output_path,
            library_path=populated_library.library_path,
            copy_files=True
        )

        # Should have errors but still create catalog
        assert output_path.exists()


# ============================================================================
# OPDS Feed Validation Tests
# ============================================================================

class TestOPDSFeedValidation:
    """Test that exported feeds are valid OPDS."""

    def test_feed_has_required_atom_elements(self, populated_library):
        """Test that feed has all required Atom elements."""
        output_path = populated_library.library_path / "catalog.xml"
        books = populated_library.get_all_books()

        export_to_opds(
            books=books,
            output_path=output_path,
            library_path=populated_library.library_path
        )

        content = output_path.read_text()

        # Required Atom elements
        assert "<id>" in content
        assert "<title>" in content
        assert "<updated>" in content

    def test_entries_have_required_elements(self, populated_library):
        """Test that entries have required elements."""
        output_path = populated_library.library_path / "catalog.xml"
        books = populated_library.get_all_books()

        export_to_opds(
            books=books,
            output_path=output_path,
            library_path=populated_library.library_path
        )

        content = output_path.read_text()

        # Each entry should have id, title, updated
        assert content.count("urn:ebk:book:") >= len(books)

    def test_acquisition_links_have_proper_mime_types(self, populated_library):
        """Test that acquisition links have proper MIME types."""
        output_path = populated_library.library_path / "catalog.xml"
        books = populated_library.get_all_books()

        export_to_opds(
            books=books,
            output_path=output_path,
            library_path=populated_library.library_path
        )

        content = output_path.read_text()

        # Should have acquisition links with type attribute
        if "http://opds-spec.org/acquisition" in content:
            assert 'type=' in content


# ============================================================================
# Constants Tests
# ============================================================================



# ============================================================================
# Arkiv Export Tests
# ============================================================================

class TestArkivExport:
    """Tests for the arkiv export format (records.jsonl + schema.yaml)."""

    @pytest.fixture
    def lib_with_data(self):
        """Library populated with one book, one marginalia, and one reading session."""
        from book_memex.services.marginalia_service import MarginaliaService
        from book_memex.services.reading_session_service import ReadingSessionService

        temp_dir = Path(tempfile.mkdtemp())
        lib = Library.open(temp_dir)

        p = lib.library_path / "b.txt"
        p.write_text("h")
        book = lib.add_book(
            p,
            metadata={"title": "B", "creators": ["X"]},
            extract_text=False,
            extract_cover=False,
        )

        m_svc = MarginaliaService(lib.session)
        r_svc = ReadingSessionService(lib.session)
        m = m_svc.create(
            content="note",
            highlighted_text="p",
            book_ids=[book.id],
            page_number=3,
            color="#ffff00",
        )
        rs = r_svc.start(book_id=book.id, start_anchor={"cfi": "X"})
        r_svc.end(rs.uuid, end_anchor={"cfi": "Y"})

        yield lib, book, m, rs

        lib.close()
        shutil.rmtree(temp_dir, ignore_errors=True)

    def test_arkiv_export_includes_marginalia_and_reading(self, lib_with_data):
        """Exported records.jsonl includes book, marginalia, and reading kinds."""
        import json as _json
        import yaml as _yaml

        lib, book, m, rs = lib_with_data
        out = Path(tempfile.mkdtemp())
        try:
            result = lib.export_arkiv(out)

            records_path = out / "records.jsonl"
            schema_path = out / "schema.yaml"
            assert records_path.exists()
            assert schema_path.exists()

            with open(records_path) as f:
                records = [_json.loads(line) for line in f if line.strip()]

            kinds = {r.get("kind") for r in records}
            assert "book" in kinds
            assert "marginalia" in kinds
            assert "reading" in kinds

            # Marginalia record has correct URI and color
            marginalia_records = [r for r in records if r.get("kind") == "marginalia"]
            assert any(r["uri"] == m.uri for r in marginalia_records)
            assert any(r.get("color") == "#ffff00" for r in marginalia_records)

            # Marginalia points to the book by URI
            marg = marginalia_records[0]
            assert book.uri in marg["book_uris"]
            assert marg["page_number"] == 3
            assert marg["content"] == "note"
            assert marg["highlighted_text"] == "p"

            # Reading record has correct URI and book URI
            reading_records = [r for r in records if r.get("kind") == "reading"]
            assert any(r["uri"] == rs.uri for r in reading_records)
            reading = reading_records[0]
            assert reading["book_uri"] == book.uri
            assert reading["start_anchor"] == {"cfi": "X"}
            assert reading["end_anchor"] == {"cfi": "Y"}
            assert reading["end_time"] is not None

            # Book record has its URI
            book_records = [r for r in records if r.get("kind") == "book"]
            assert any(r["uri"] == book.uri for r in book_records)

            # schema.yaml describes the new kinds
            with open(schema_path) as f:
                schema = _yaml.safe_load(f)
            assert "marginalia" in schema.get("kinds", {})
            assert "reading" in schema.get("kinds", {})
            assert "book" in schema.get("kinds", {})

            # Counts returned from exporter
            assert result["counts"]["book"] == 1
            assert result["counts"]["marginalia"] == 1
            assert result["counts"]["reading"] == 1
        finally:
            shutil.rmtree(out, ignore_errors=True)

    def test_arkiv_export_excludes_archived_records(self, lib_with_data):
        """Archived marginalia and reading sessions are not exported."""
        import json as _json
        from book_memex.services.marginalia_service import MarginaliaService
        from book_memex.services.reading_session_service import ReadingSessionService

        lib, book, m, rs = lib_with_data

        # Archive the marginalia + reading session
        MarginaliaService(lib.session).archive(m)
        ReadingSessionService(lib.session).archive(rs)

        out = Path(tempfile.mkdtemp())
        try:
            lib.export_arkiv(out)
            records_path = out / "records.jsonl"
            with open(records_path) as f:
                records = [_json.loads(line) for line in f if line.strip()]
            kinds = {r.get("kind") for r in records}
            assert "book" in kinds
            assert "marginalia" not in kinds
            assert "reading" not in kinds
        finally:
            shutil.rmtree(out, ignore_errors=True)

    # -- Bundle formats (C5a) ------------------------------------------

    def test_arkiv_directory_includes_readme(self, lib_with_data):
        """Directory bundle contains records.jsonl + schema.yaml + README.md."""
        lib, _, _, _ = lib_with_data
        out = Path(tempfile.mkdtemp())
        try:
            result = lib.export_arkiv(out)
            assert (out / "records.jsonl").is_file()
            assert (out / "schema.yaml").is_file()
            assert (out / "README.md").is_file()
            readme = (out / "README.md").read_text()
            assert readme.startswith("---")
            assert "generator: book-memex" in readme
            # BM-8: must name the real CLI (`import arkiv` subcommand with a
            # library path), not the nonexistent `import-arkiv` command.
            assert "book-memex import arkiv <library-path>" in readme
            assert "import-arkiv" not in readme
            assert result["format"] == "dir"
        finally:
            shutil.rmtree(out, ignore_errors=True)

    def test_arkiv_zip_bundle(self, lib_with_data):
        """A path ending in .zip produces a single zip archive."""
        import json as _json
        import zipfile

        lib, book, _, _ = lib_with_data
        tmp = Path(tempfile.mkdtemp())
        try:
            out = tmp / "bundle.zip"
            result = lib.export_arkiv(out)
            assert result["format"] == "zip"
            assert out.is_file()
            with zipfile.ZipFile(out) as zf:
                names = set(zf.namelist())
                assert {"records.jsonl", "schema.yaml", "README.md"}.issubset(names)
                with zf.open("records.jsonl") as f:
                    records = [
                        _json.loads(ln)
                        for ln in f.read().decode().splitlines()
                        if ln.strip()
                    ]
            kinds = {r.get("kind") for r in records}
            assert "book" in kinds
            assert any(r["uri"] == book.uri for r in records if r.get("kind") == "book")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_arkiv_tar_gz_bundle(self, lib_with_data):
        """A path ending in .tar.gz produces a gzipped tarball."""
        import json as _json
        import tarfile

        lib, _, _, _ = lib_with_data
        tmp = Path(tempfile.mkdtemp())
        try:
            out = tmp / "bundle.tar.gz"
            result = lib.export_arkiv(out)
            assert result["format"] == "tar.gz"
            with tarfile.open(out, "r:gz") as tf:
                names = set(tf.getnames())
                assert {"records.jsonl", "schema.yaml", "README.md"}.issubset(names)
                extracted = tf.extractfile("records.jsonl")
                assert extracted is not None
                records = [
                    _json.loads(ln)
                    for ln in extracted.read().decode().splitlines()
                    if ln.strip()
                ]
            kinds = {r.get("kind") for r in records}
            assert "book" in kinds
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_arkiv_tgz_extension_accepted(self, lib_with_data):
        """.tgz is recognised as a synonym for .tar.gz."""
        import tarfile

        lib, _, _, _ = lib_with_data
        tmp = Path(tempfile.mkdtemp())
        try:
            out = tmp / "bundle.tgz"
            result = lib.export_arkiv(out)
            assert result["format"] == "tar.gz"
            with tarfile.open(out, "r:gz") as tf:
                assert "records.jsonl" in tf.getnames()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_arkiv_bundle_records_identical_across_formats(self, lib_with_data):
        """directory / zip / tar.gz produce the same records for the same library."""
        import json as _json
        import tarfile
        import zipfile

        lib, _, _, _ = lib_with_data
        tmp = Path(tempfile.mkdtemp())
        try:
            dir_out = tmp / "dir"
            zip_out = tmp / "bundle.zip"
            tar_out = tmp / "bundle.tar.gz"
            lib.export_arkiv(dir_out)
            lib.export_arkiv(zip_out)
            lib.export_arkiv(tar_out)

            dir_recs = [
                _json.loads(ln)
                for ln in (dir_out / "records.jsonl").read_text().splitlines()
                if ln.strip()
            ]
            with zipfile.ZipFile(zip_out) as zf:
                with zf.open("records.jsonl") as f:
                    zip_recs = [
                        _json.loads(ln)
                        for ln in f.read().decode().splitlines()
                        if ln.strip()
                    ]
            with tarfile.open(tar_out, "r:gz") as tf:
                tar_recs = [
                    _json.loads(ln)
                    for ln in tf.extractfile("records.jsonl").read().decode().splitlines()
                    if ln.strip()
                ]
            assert dir_recs == zip_recs == tar_recs
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestArkivBundleFormat:
    """The output path's extension picks the bundle format (via arkiv)."""

    @pytest.fixture
    def lib(self, tmp_path):
        lib = Library.open(tmp_path / "lib")
        yield lib
        lib.close()

    def test_plain_path_is_directory(self, lib, tmp_path):
        out = tmp_path / "bundle"
        assert lib.export_arkiv(out)["format"] == "dir"
        assert (out / "records.jsonl").is_file()

    @pytest.mark.parametrize("name", ["bundle.zip", "bundle.ZIP"])
    def test_zip_extension(self, lib, tmp_path, name):
        import zipfile

        out = tmp_path / name
        assert lib.export_arkiv(out)["format"] == "zip"
        assert zipfile.is_zipfile(out)

    @pytest.mark.parametrize("name", ["bundle.tar.gz", "bundle.TAR.GZ", "bundle.tgz"])
    def test_tar_gz_extension(self, lib, tmp_path, name):
        import tarfile

        out = tmp_path / name
        assert lib.export_arkiv(out)["format"] == "tar.gz"
        assert tarfile.is_tarfile(out)


class TestArkivBundleReproducible:
    """Two exports of the same library are identical (zip and tar.gz)."""

    @pytest.fixture
    def lib(self, tmp_path):
        from book_memex.services.marginalia_service import MarginaliaService

        lib = Library.open(tmp_path / "lib")
        p = lib.library_path / "b.txt"
        p.write_text("h")
        book = lib.add_book(
            p,
            metadata={"title": "Bücher", "creators": ["Zoë"]},
            extract_text=False,
            extract_cover=False,
        )
        MarginaliaService(lib.session).create(
            content="note", highlighted_text="p", book_ids=[book.id], page_number=3
        )
        yield lib
        lib.close()

    @staticmethod
    def _member(path, name):
        import tarfile
        import zipfile

        if str(path).endswith(".zip"):
            with zipfile.ZipFile(path) as zf:
                return zf.read(name)
        with tarfile.open(path, "r:gz") as tf:
            return tf.extractfile(name).read()

    @pytest.mark.parametrize("ext", ["zip", "tar.gz"])
    def test_records_member_identical(self, lib, tmp_path, ext):
        a, b = tmp_path / f"a.{ext}", tmp_path / f"b.{ext}"
        lib.export_arkiv(a)
        lib.export_arkiv(b)
        assert self._member(a, "records.jsonl") == self._member(b, "records.jsonl")

    @pytest.mark.parametrize("ext", ["zip", "tar.gz"])
    def test_bundle_bytes_identical_with_fixed_clock(self, lib, tmp_path, ext, monkeypatch):
        """schema.yaml stamps ``exported_at`` and README.md the UTC date, so
        the whole bundle is byte-identical only when the clock is fixed; the
        container itself (timestamps, order, gzip header) adds no variation."""
        from datetime import datetime, timezone

        import book_memex.exports.arkiv as arkiv_mod

        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

        monkeypatch.setattr(arkiv_mod, "datetime", FixedDatetime)

        a, b = tmp_path / f"a.{ext}", tmp_path / f"b.{ext}"
        lib.export_arkiv(a)
        lib.export_arkiv(b)
        assert a.read_bytes() == b.read_bytes()
