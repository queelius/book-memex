"""Adding personal tags to a book that already has some must persist.

The JSON column is not mutation-tracked; appending to the loaded list in
place and assigning the same object back was never flushed.
"""
from book_memex.db.models import Book, PersonalMetadata
from book_memex.library_db import Library
from book_memex.services.personal_metadata_service import PersonalMetadataService


def test_second_add_personal_tags_persists(tmp_path):
    lib = Library.open(tmp_path / "lib")
    try:
        book = Book(unique_id="u1", title="One")
        lib.session.add(book)
        lib.session.commit()
        svc = PersonalMetadataService(lib.session)

        svc.add_personal_tags(book.id, ["first"])
        svc.add_personal_tags(book.id, ["second", "first"])

        lib.session.expire_all()
        pm = lib.session.query(PersonalMetadata).filter_by(book_id=book.id).one()
        assert pm.personal_tags == ["first", "second"]
    finally:
        lib.close()
