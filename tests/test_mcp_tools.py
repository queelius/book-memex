"""Tests for MCP tool implementations."""
import pytest
from book_memex.library_db import Library
from book_memex.mcp.tools import update_books_impl


@pytest.fixture
def lib(tmp_path):
    """Create a test library."""
    library = Library.open(tmp_path / "test-lib")
    yield library
    library.close()




@pytest.fixture
def populated_library(lib):
    """Library with sample books for testing."""
    from book_memex.db.models import Book, Author
    import uuid
    session = lib.session

    author = Author(name="Test Author", sort_name="Author, Test")
    session.add(author)
    session.flush()

    book = Book(title="Test Book", language="en", unique_id=str(uuid.uuid4())[:32])
    book.authors.append(author)
    session.add(book)

    book2 = Book(title="Second Book", language="fr", unique_id=str(uuid.uuid4())[:32])
    book2.authors.append(author)
    session.add(book2)

    session.commit()
    return lib




class TestUpdateBooks:
    def test_update_scalar_field(self, populated_library):
        books = populated_library.get_all_books()
        book_id = books[0].id
        result = update_books_impl(
            populated_library.session,
            {str(book_id): {"title": "Updated Title"}}
        )
        assert book_id in result["updated"]
        assert not result["errors"]
        book = populated_library.get_book(book_id)
        assert book.title == "Updated Title"

    def test_update_personal_metadata(self, populated_library):
        books = populated_library.get_all_books()
        book_id = books[0].id
        result = update_books_impl(
            populated_library.session,
            {str(book_id): {"rating": 4.5, "reading_status": "reading"}}
        )
        assert book_id in result["updated"]
        book = populated_library.get_book(book_id)
        assert book.personal is not None
        assert book.personal.rating == 4.5
        assert book.personal.reading_status == "reading"

    def test_add_tags(self, populated_library):
        books = populated_library.get_all_books()
        book_id = books[0].id
        result = update_books_impl(
            populated_library.session,
            {str(book_id): {"add_tags": ["Test/Tag1", "Test/Tag2"]}}
        )
        assert book_id in result["updated"]
        book = populated_library.get_book(book_id)
        tag_paths = [t.path for t in book.tags]
        assert "Test/Tag1" in tag_paths

    def test_add_authors(self, populated_library):
        books = populated_library.get_all_books()
        book_id = books[0].id
        result = update_books_impl(
            populated_library.session,
            {str(book_id): {"add_authors": ["New Author"]}}
        )
        assert book_id in result["updated"]
        book = populated_library.get_book(book_id)
        author_names = [a.name for a in book.authors]
        assert "New Author" in author_names

    def test_remove_authors(self, populated_library):
        books = populated_library.get_all_books()
        book_id = books[0].id
        result = update_books_impl(
            populated_library.session,
            {str(book_id): {"remove_authors": ["Test Author"]}}
        )
        assert book_id in result["updated"]
        book = populated_library.get_book(book_id)
        author_names = [a.name for a in book.authors]
        assert "Test Author" not in author_names

    def test_batch_update(self, populated_library):
        books = populated_library.get_all_books()
        updates = {
            str(books[0].id): {"language": "de"},
            str(books[1].id): {"language": "es"},
        }
        result = update_books_impl(populated_library.session, updates)
        assert len(result["updated"]) == 2

    def test_unknown_field_returns_error(self, populated_library):
        books = populated_library.get_all_books()
        book_id = books[0].id
        result = update_books_impl(
            populated_library.session,
            {str(book_id): {"nonexistent_field": "value"}}
        )
        assert book_id in result["errors"] or str(book_id) in result["errors"]

    def test_invalid_book_id_returns_error(self, populated_library):
        result = update_books_impl(
            populated_library.session,
            {"99999": {"title": "Ghost"}}
        )
        assert 99999 in result["errors"] or "99999" in result["errors"]

    def test_merge_into(self, populated_library):
        books = populated_library.get_all_books()
        if len(books) < 2:
            pytest.skip("Need at least 2 books")
        source_id = books[1].id
        target_id = books[0].id
        result = update_books_impl(
            populated_library.session,
            {str(source_id): {"merge_into": target_id}}
        )
        assert source_id in result["updated"]
        assert populated_library.get_book(source_id) is None

    def test_merge_preserves_source_data(self, populated_library):
        """BM-6: merge_into must move the source's identifiers, reading
        sessions, and personal metadata to the target, and re-link its
        marginalia, rather than destroying them by cascade."""
        from book_memex.db.models import (
            Book, Identifier, ReadingSession, PersonalMetadata, Marginalia,
        )

        session = populated_library.session
        books = populated_library.get_all_books()
        target_id = books[0].id
        source = books[1]
        source_id = source.id

        session.add(Identifier(book_id=source_id, scheme="isbn", value="9780000000001"))
        session.add(ReadingSession(book_id=source_id, pages_read=42))
        session.add(PersonalMetadata(book_id=source_id, rating=5))
        marg = Marginalia(content="a highlight on the source")
        marg.books.append(source)
        session.add(marg)
        session.commit()
        marg_id = marg.id

        result = update_books_impl(
            session, {str(source_id): {"merge_into": target_id}}
        )
        assert source_id in result["updated"], result
        session.expire_all()

        assert session.get(Book, source_id) is None
        target = session.get(Book, target_id)
        assert any(i.value == "9780000000001" for i in target.identifiers)
        assert len(target.sessions) >= 1
        assert target.personal is not None and target.personal.rating == 5
        # The highlight is re-pointed at the target, not orphaned.
        marg = session.get(Marginalia, marg_id)
        assert marg is not None and target in marg.books

    def test_merge_with_other_fields_rejected(self, populated_library):
        books = populated_library.get_all_books()
        if len(books) < 2:
            pytest.skip("Need at least 2 books")
        result = update_books_impl(
            populated_library.session,
            {str(books[1].id): {"merge_into": books[0].id, "title": "Conflict"}}
        )
        assert books[1].id in result["errors"] or str(books[1].id) in result["errors"]

    def test_non_integer_book_id_returns_error(self, populated_library):
        result = update_books_impl(
            populated_library.session,
            {"abc": {"title": "Bad ID"}}
        )
        assert "abc" in result["errors"]
        assert not result["updated"]

    def test_partial_batch_error_does_not_rollback_success(self, populated_library):
        books = populated_library.get_all_books()
        book_id = books[0].id
        result = update_books_impl(
            populated_library.session,
            {
                str(book_id): {"title": "Partial Success"},
                "99999": {"title": "Ghost"},
            }
        )
        assert book_id in result["updated"]
        assert 99999 in result["errors"]
        book = populated_library.get_book(book_id)
        assert book.title == "Partial Success"




