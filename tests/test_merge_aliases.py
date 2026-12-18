"""One merge service, merged-away URIs that keep resolving, notes that
survive a hard delete, and the book change cursor (audit 2026-12-17,
book-A-B15, book-A-B16; memex contract C16)."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import text

from book_memex.db.models import (
    Book, BookAlias, File, Marginalia, PersonalMetadata, ReadingSession,
    Review, Tombstone,
)
from book_memex.library_db import Library
from book_memex.mcp.tools import (
    archive_record_impl, get_record_impl, list_marginalia_impl, update_books_impl,
)
from book_memex.services.book_lifecycle import hard_delete_book
from book_memex.services.marginalia_service import MarginaliaService, UnknownBookError
from book_memex.services.text_extraction import reindex_book_metadata


@pytest.fixture
def lib(tmp_path):
    library = Library.open(tmp_path / "lib")
    yield library
    library.close()


def _book(lib, uid, title, *, file_hash=None, personal=None, **fields):
    book = Book(unique_id=uid, title=title, **fields)
    lib.session.add(book)
    lib.session.flush()
    if file_hash:
        lib.session.add(File(book_id=book.id, path=f"files/{uid}.epub", format="epub",
                             file_hash=file_hash, size_bytes=1))
    if personal is not None:
        lib.session.add(PersonalMetadata(book_id=book.id, **personal))
    lib.session.flush()
    reindex_book_metadata(lib.session, book.id)
    lib.session.commit()
    return book


def _fts_rows(lib, book_id):
    return lib.session.execute(
        text("SELECT COUNT(*) FROM books_fts WHERE book_id = :b"), {"b": book_id}
    ).scalar()


# --- one merge service -----------------------------------------------------


def _pair(lib):
    target = _book(lib, "target-1", "Target", file_hash="a" * 64,
                   personal={"rating": 3, "reading_status": "unread",
                             "personal_tags": ["keep"]})
    source = _book(lib, "source-1", "Source", file_hash="b" * 64, subtitle="Sub",
                   personal={"rating": 5, "reading_status": "read", "favorite": True,
                             "personal_tags": ["moved"],
                             "date_finished": datetime(2024, 5, 1)})
    lib.session.add(ReadingSession(book_id=source.id, start_time=datetime(2024, 1, 1)))
    lib.session.add(Review(book_id=source.id, content="worth it", rating=5))
    lib.session.commit()
    note = MarginaliaService(lib.session).create(content="about the source",
                                                 book_ids=[source.id])
    return target, source, note


def _assert_merged(lib, target_id, source_id, note_uuid):
    lib.session.expire_all()
    target = lib.session.get(Book, target_id)
    assert lib.session.get(Book, source_id) is None
    assert sorted(f.file_hash[0] for f in target.files) == ["a", "b"]
    assert target.subtitle == "Sub"
    assert target.personal.rating == 5
    assert target.personal.reading_status == "read"
    assert target.personal.favorite is True
    assert target.personal.date_finished == datetime(2024, 5, 1)
    assert target.personal.personal_tags == ["keep", "moved"]
    assert len(target.sessions) == 1
    assert [r.content for r in target.reviews] == ["worth it"]
    note = lib.session.query(Marginalia).filter_by(uuid=note_uuid).one()
    assert [b.id for b in note.books] == [target_id]
    alias = lib.session.get(BookAlias, "source-1")
    assert alias is not None and alias.book_id == target_id
    assert alias.merged_at.endswith("Z")
    # books_fts: the source's row is gone, the target has exactly one
    assert _fts_rows(lib, source_id) == 0
    assert _fts_rows(lib, target_id) == 1


def test_library_merge_moves_everything(lib):
    target, source, note = _pair(lib)
    tid, sid = target.id, source.id
    merged, deleted = lib.merge_books(tid, [sid])
    assert deleted == [sid]
    _assert_merged(lib, tid, sid, note.uuid)


def test_mcp_merge_is_the_same_merge(lib):
    """The MCP path used to drop status, dates and personal tags, and left
    reviews behind to cascade away."""
    target, source, note = _pair(lib)
    tid, sid = target.id, source.id
    result = update_books_impl(lib.session, updates={source.uri: {"merge_into": tid}})
    assert not result.get("errors"), result
    _assert_merged(lib, tid, sid, note.uuid)


def test_mcp_merge_accepts_a_target_uri(lib):
    target, source, note = _pair(lib)
    tid, sid = target.id, source.id
    result = update_books_impl(lib.session, updates={source.uri: {"merge_into": target.uri}})
    assert not result.get("errors"), result
    _assert_merged(lib, tid, sid, note.uuid)


def test_merge_into_itself_is_refused(lib):
    book = _book(lib, "solo", "Solo")
    result = update_books_impl(lib.session, updates={book.uri: {"merge_into": book.id}})
    assert result.get("errors"), result
    assert lib.session.get(Book, book.id) is not None


def test_merge_moves_every_file_with_new_content(lib):
    target = _book(lib, "t", "T", file_hash="c" * 64)
    source = _book(lib, "s", "S", file_hash="d" * 64)
    lib.session.add(File(book_id=source.id, path="files/s2.pdf", format="pdf",
                         file_hash="e" * 64, size_bytes=1))
    lib.session.commit()
    lib.merge_books(target.id, [source.id])
    lib.session.expire_all()
    hashes = sorted(f.file_hash for f in lib.session.get(Book, target.id).files)
    assert hashes == ["c" * 64, "d" * 64, "e" * 64]


# --- merged-away URIs keep resolving --------------------------------------


def test_get_record_follows_the_alias(lib):
    target, source, _ = _pair(lib)
    source_uri, target_uri, tid = source.uri, target.uri, target.id
    lib.merge_books(tid, [source.id])

    record = get_record_impl(lib.session, uri=source_uri)
    assert record["uri"] == source_uri            # as requested
    assert record["merged_into"] == target_uri    # the survivor
    assert record["unique_id"] == "target-1"
    assert "merged_into" not in get_record_impl(lib.session, uri=target_uri)

    # with a fragment: the URI still drops it, the fragment is echoed
    with_fragment = get_record_impl(lib.session, uri=source_uri + "#page=2")
    assert with_fragment["uri"] == source_uri
    assert with_fragment["fragment"] == "page=2"


def test_alias_chains_resolve_to_the_end(lib):
    a = _book(lib, "a", "A")
    b = _book(lib, "b", "B")
    c = _book(lib, "c", "C")
    a_uri, c_uri = a.uri, c.uri
    lib.merge_books(b.id, [a.id])   # a -> b
    lib.merge_books(c.id, [b.id])   # b -> c, so a -> c
    assert get_record_impl(lib.session, uri=a_uri)["merged_into"] == c_uri
    assert lib.session.get(BookAlias, "a").book_id == c.id


def test_notes_can_target_a_merged_away_uri(lib):
    target, source, _ = _pair(lib)
    source_uri, tid = source.uri, target.id
    lib.merge_books(tid, [source.id])
    from book_memex.mcp.tools import add_marginalia_impl

    created = add_marginalia_impl(lib.session, body="later note", target_uris=[source_uri])
    assert created["target_uris"] == [lib.session.get(Book, tid).uri]


def test_reimporting_a_merged_away_id_joins_the_survivor(lib, tmp_path):
    target, source, _ = _pair(lib)
    tid = target.id
    lib.merge_books(tid, [source.id])
    service = lib.import_service
    book_from_alias = service.session.query(Book).filter_by(unique_id="source-1").first()
    assert book_from_alias is None
    from book_memex.services.book_merge import resolve_alias

    assert resolve_alias(lib.session, "source-1").id == tid


def test_hard_delete_of_the_survivor_tombstones_its_aliases(lib):
    target, source, _ = _pair(lib)
    source_uri, target_uri, tid = source.uri, target.uri, target.id
    lib.merge_books(tid, [source.id])
    hard_delete_book(lib.session, lib.session.get(Book, tid))
    stones = {t.uri for t in lib.session.query(Tombstone).all()}
    assert {source_uri, target_uri} <= stones
    assert lib.session.query(BookAlias).count() == 0
    assert get_record_impl(lib.session, uri=source_uri)["status"] == "not_found"


def test_archive_by_merged_away_uri_acts_on_the_survivor(lib):
    target, source, _ = _pair(lib)
    target_uri, tid = target.uri, target.id
    source_uri = source.uri
    lib.merge_books(tid, [source.id])
    result = archive_record_impl(lib.session, uri=source_uri)
    assert result["uri"] == target_uri
    assert lib.session.get(Book, tid).archived_at is not None


# --- notes survive a hard delete (book-A-B15) -----------------------------


def test_hard_delete_keeps_the_note_and_its_target(lib):
    book = _book(lib, "gone", "Gone")
    other = _book(lib, "stays", "Stays")
    uri, other_uri = book.uri, other.uri
    highlight = MarginaliaService(lib.session).create(
        highlighted_text="a passage", book_ids=[book.id], page_number=3)
    cross = MarginaliaService(lib.session).create(
        content="compare", book_ids=[book.id, other.id])
    assert highlight.scope == "highlight"

    hard_delete_book(lib.session, book)
    lib.session.expire_all()
    highlight = lib.session.query(Marginalia).filter_by(uuid=highlight.uuid).one()
    cross = lib.session.query(Marginalia).filter_by(uuid=cross.uuid).one()

    assert highlight.books == []
    assert highlight.orphan_book_uris == [uri]
    assert highlight.target_uris == [uri]
    assert highlight.scope == "highlight"          # not a collection note now
    assert set(cross.target_uris) == {uri, other_uri}
    assert cross.scope == "cross_book_note"

    record = get_record_impl(lib.session, uri=highlight.uri)
    assert record["target_uris"] == [uri]
    assert record["book_uris"] == []
    # the SQL scope (list_marginalia, library_stats) agrees with the property
    listed = list_marginalia_impl(lib.session, scope="highlight")
    assert [m["uri"] for m in listed["marginalia"]] == [highlight.uri]


def test_reimport_relinks_orphaned_notes(lib, tmp_path):
    src = tmp_path / "again.txt"
    src.write_text("some text for a book")
    book = lib.add_book(src, metadata={"title": "Again", "creators": ["A"]},
                        extract_text=False, extract_cover=False)
    uid, uri = book.unique_id, book.uri
    note = MarginaliaService(lib.session).create(content="mine", book_ids=[book.id])
    hard_delete_book(lib.session, book, library_path=lib.library_path, delete_files=True)

    again = lib.add_book(src, metadata={"title": "Again", "creators": ["A"]},
                         extract_text=False, extract_cover=False)
    assert again.unique_id == uid
    lib.session.expire_all()
    note = lib.session.query(Marginalia).filter_by(uuid=note.uuid).one()
    assert [b.uri for b in note.books] == [uri]
    assert not note.orphan_book_uris


def test_marginalia_service_rejects_unknown_book_ids(lib):
    book = _book(lib, "known", "Known")
    service = MarginaliaService(lib.session)
    with pytest.raises(UnknownBookError):
        service.create(highlighted_text="x", book_ids=[book.id + 999])
    with pytest.raises(LookupError):
        service.create(content="x", book_ids=[book.id + 999])
    with pytest.raises(ValueError):   # REST maps ValueError to 400
        service.create(content="x", book_ids=[book.id + 999])
    assert lib.session.query(Marginalia).count() == 0
    note = service.create(content="ok", book_ids=[book.id])
    with pytest.raises(UnknownBookError):
        service.update(note.id, content="changed", book_ids=[book.id, book.id + 999])
    lib.session.expire_all()
    kept = lib.session.query(Marginalia).one()
    assert [b.id for b in kept.books] == [book.id]
    assert kept.content == "ok"


# --- the book change cursor (C16) -----------------------------------------


def _age(lib, book):
    old = datetime(2020, 1, 1)
    lib.session.execute(text("UPDATE books SET updated_at = :t WHERE id = :i"),
                        {"t": old, "i": book.id})
    lib.session.commit()
    lib.session.expire_all()
    return old


def test_personal_metadata_edit_bumps_book_updated_at(lib):
    book = _book(lib, "cur", "Cursor", personal={"rating": 1})
    old = _age(lib, book)
    lib.session.get(Book, book.id).personal.rating = 4
    lib.session.commit()
    lib.session.expire_all()
    assert lib.session.get(Book, book.id).updated_at > old


def test_tag_and_author_changes_bump_book_updated_at(lib):
    book = _book(lib, "cur2", "Cursor")
    old = _age(lib, book)
    update_books_impl(lib.session, updates={book.uri: {"add_authors": ["New Author"]}})
    lib.session.expire_all()
    assert lib.session.get(Book, book.id).updated_at > old


def test_archive_and_restore_bump_updated_at(lib):
    from book_memex.services.book_lifecycle import archive_book, restore_book

    book = _book(lib, "cur3", "Cursor")
    old = _age(lib, book)
    archive_book(lib.session, lib.session.get(Book, book.id))
    archived_at_bump = lib.session.get(Book, book.id).updated_at
    assert archived_at_bump > old
    _age(lib, book)
    restore_book(lib.session, lib.session.get(Book, book.id))
    assert lib.session.get(Book, book.id).updated_at > old


def test_reading_session_has_a_change_cursor(lib):
    from book_memex.services.reading_session_service import ReadingSessionService

    book = _book(lib, "rs", "Reading")
    service = ReadingSessionService(lib.session)
    rs = service.start(book.id)
    first = rs.updated_at
    assert first is not None
    lib.session.execute(text("UPDATE reading_sessions SET updated_at = :t WHERE id = :i"),
                        {"t": first - timedelta(days=1), "i": rs.id})
    lib.session.commit()
    lib.session.expire_all()
    rs = lib.session.get(ReadingSession, rs.id)
    service.archive(rs)
    assert rs.updated_at > first - timedelta(days=1)
    assert get_record_impl(lib.session, uri=rs.uri)["updated_at"]
