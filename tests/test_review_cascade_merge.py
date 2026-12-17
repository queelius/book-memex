"""Reviews and view overrides survive merges; a reviewed book can be deleted.

Audit 2026-12-17, book-A-B4: ``Review.book`` used ``backref='reviews'`` with
the default cascade, so deleting a Book nulled ``reviews.book_id`` (NOT NULL)
and hard delete, ``Library.merge_books`` and MCP ``merge_into`` all failed
for any book with a review. View overrides were silently cascade-deleted on
merge.
"""
import pytest

from book_memex.db.models import Book, Review, View, ViewOverride
from book_memex.library_db import Library
from book_memex.mcp.tools import update_books_impl


@pytest.fixture
def lib(tmp_path):
    lib = Library.open(tmp_path / "lib")
    yield lib
    lib.close()


def _books(lib, *titles):
    books = [Book(unique_id=f"u{i}", title=t) for i, t in enumerate(titles)]
    lib.session.add_all(books)
    lib.session.commit()
    return [b.id for b in books]


def test_hard_delete_of_reviewed_book(lib):
    keep, gone = _books(lib, "Keep", "Gone")
    lib.add_review(gone, "great book")
    lib.add_review(keep, "also fine")

    lib.delete_book(gone, hard=True)

    assert lib.session.get(Book, gone) is None
    assert [(r.book_id, r.content) for r in lib.session.query(Review)] == [(keep, "also fine")]


def test_soft_delete_keeps_reviews(lib):
    (bid,) = _books(lib, "One")
    lib.add_review(bid, "kept")
    lib.delete_book(bid)
    assert lib.session.query(Review).filter_by(book_id=bid).count() == 1


def test_library_merge_moves_reviews(lib):
    primary, secondary = _books(lib, "Primary", "Secondary")
    lib.add_review(primary, "on primary")
    lib.add_review(secondary, "on secondary")

    merged, deleted = lib.merge_books(primary, [secondary])

    assert deleted == [secondary]
    lib.session.expire_all()
    assert sorted(r.content for r in lib.session.query(Review).filter_by(book_id=primary)) == [
        "on primary", "on secondary",
    ]
    assert lib.session.query(Review).count() == 2


def test_mcp_merge_into_moves_reviews(lib):
    target, source = _books(lib, "Target", "Source")
    lib.add_review(source, "on source")

    r = update_books_impl(lib.session, {str(source): {"merge_into": target}})

    assert r == {"updated": [source], "errors": {}}
    lib.session.expire_all()
    assert lib.session.get(Book, source) is None
    assert [rv.content for rv in lib.session.query(Review).filter_by(book_id=target)] == ["on source"]


@pytest.mark.parametrize("merge", ["library", "mcp"])
def test_merge_moves_view_overrides(lib, merge):
    target, source = _books(lib, "Target", "Source")
    v1 = View(name="v1", definition={})
    v2 = View(name="v2", definition={})
    lib.session.add_all([v1, v2])
    lib.session.flush()
    lib.session.add_all([
        # Only the source has an override in v1: it moves.
        ViewOverride(view_id=v1.id, book_id=source, title="Source title in v1"),
        # Both have one in v2: the target's wins, gaining the source's
        # description, which the target lacked.
        ViewOverride(view_id=v2.id, book_id=target, title="Target title in v2"),
        ViewOverride(view_id=v2.id, book_id=source, title="ignored", description="from source"),
    ])
    lib.session.commit()

    if merge == "library":
        lib.merge_books(target, [source])
    else:
        assert update_books_impl(lib.session, {str(source): {"merge_into": target}})["errors"] == {}

    lib.session.expire_all()
    rows = {
        (o.view_id, o.title, o.description)
        for o in lib.session.query(ViewOverride).filter_by(book_id=target)
    }
    assert rows == {
        (v1.id, "Source title in v1", None),
        (v2.id, "Target title in v2", "from source"),
    }
    assert lib.session.query(ViewOverride).filter_by(book_id=source).count() == 0
