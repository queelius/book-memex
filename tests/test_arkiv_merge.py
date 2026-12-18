"""Arkiv import: identifiers as a list, one transaction, a real ``merge``,
search after import, orphan targets, and authored data surviving
re-import (audit 2026-12-17, book-A-B10, B11, B12, B15; contract C7, C21)."""
from __future__ import annotations

import json
from datetime import datetime

import pytest
from sqlalchemy import text

from book_memex.db.models import Book, Identifier, Marginalia, PersonalMetadata, ReadingSession
from book_memex.library_db import Library
from book_memex.services.arkiv_import import import_arkiv
from book_memex.services.marginalia_service import MarginaliaService


@pytest.fixture
def lib(tmp_path):
    library = Library.open(tmp_path / "lib")
    yield library
    library.close()


def _bundle(tmp_path, records, name="bundle.jsonl"):
    path = tmp_path / name
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return path


def _book_rec(uid="u1", **extra):
    rec = {"kind": "book", "uri": f"book-memex://book/{uid}", "unique_id": uid,
           "title": "Zebra Stripes", "updated_at": "2024-01-01T00:00:00Z"}
    rec.update(extra)
    return rec


def _note_rec(uuid="n1", **extra):
    rec = {"kind": "marginalia", "uri": f"book-memex://marginalia/{uuid}", "uuid": uuid,
           "content": "note v1", "book_uris": ["book-memex://book/u1"],
           "created_at": "2024-01-01T00:00:00Z", "updated_at": "2024-01-01T00:00:00Z"}
    rec.update(extra)
    return rec


# --- identifiers (B10) ----------------------------------------------------


def test_identifiers_as_a_list_keep_every_value(lib, tmp_path):
    ids = [{"scheme": "isbn", "value": "111"}, {"scheme": "isbn", "value": "222"}]
    import_arkiv(lib, _bundle(tmp_path, [_book_rec(identifiers=ids)]))
    values = sorted(i.value for i in lib.session.query(Identifier).all())
    assert values == ["111", "222"]


def test_old_identifier_map_still_imports(lib, tmp_path):
    import_arkiv(lib, _bundle(tmp_path, [_book_rec(identifiers={"isbn": "333"})]))
    assert [(i.scheme, i.value) for i in lib.session.query(Identifier).all()] == [("isbn", "333")]


def test_reimport_with_two_identifiers_of_one_scheme_does_not_crash(lib, tmp_path):
    """MultipleResultsFound used to abort the import."""
    book = Book(unique_id="u1", title="Zebra Stripes")
    lib.session.add(book)
    lib.session.flush()
    lib.session.add_all([Identifier(book_id=book.id, scheme="isbn", value="111"),
                         Identifier(book_id=book.id, scheme="isbn", value="222")])
    lib.session.commit()
    stats = import_arkiv(lib, _bundle(tmp_path, [_book_rec(identifiers={"isbn": "222"})]))
    assert stats["books_skipped_existing"] == 1
    assert lib.session.query(Identifier).count() == 2


# --- one transaction ------------------------------------------------------


def test_a_failing_import_leaves_nothing_behind(lib, tmp_path, monkeypatch):
    from book_memex.services import arkiv_import

    def boom(*args, **kwargs):
        raise RuntimeError("bad record")

    records = [_book_rec(), _note_rec()]
    real = arkiv_import._merge_book_metadata
    monkeypatch.setattr(arkiv_import, "_merge_book_metadata", boom)
    with pytest.raises(RuntimeError):
        import_arkiv(lib, _bundle(tmp_path, records))
    monkeypatch.setattr(arkiv_import, "_merge_book_metadata", real)
    assert lib.session.query(Book).count() == 0
    assert lib.session.query(Marginalia).count() == 0
    # the session is usable afterwards
    assert import_arkiv(lib, _bundle(tmp_path, records))["books_added"] == 1


# --- search after import (B11) --------------------------------------------


def test_imported_books_are_searchable(lib, tmp_path):
    import_arkiv(lib, _bundle(tmp_path, [_book_rec()]))
    assert [b.unique_id for b in lib.search("zebra")] == ["u1"]
    rows = lib.session.execute(text("SELECT COUNT(*) FROM books_fts")).scalar()
    assert rows == 1
    import_arkiv(lib, _bundle(tmp_path, [_book_rec()]))   # again: no duplicate row
    assert lib.session.execute(text("SELECT COUNT(*) FROM books_fts")).scalar() == 1


# --- merge (B12, C7) ------------------------------------------------------


def _seed(lib, tmp_path):
    import_arkiv(lib, _bundle(tmp_path, [_book_rec(), _note_rec()], "seed.jsonl"))
    return lib.session.query(Marginalia).filter_by(uuid="n1").one()


def test_without_merge_an_existing_note_is_left_alone(lib, tmp_path):
    _seed(lib, tmp_path)
    newer = _note_rec(content="note v2", updated_at="2030-01-01T00:00:00Z")
    stats = import_arkiv(lib, _bundle(tmp_path, [newer]))
    assert stats["marginalia_skipped_existing"] == 1 and stats["marginalia_updated"] == 0
    assert lib.session.query(Marginalia).one().content == "note v1"


def test_merge_takes_the_newer_note(lib, tmp_path):
    _seed(lib, tmp_path)
    newer = _note_rec(content="note v2", updated_at="2030-01-01T00:00:00Z")
    stats = import_arkiv(lib, _bundle(tmp_path, [newer]), merge=True)
    assert stats["marginalia_updated"] == 1
    note = lib.session.query(Marginalia).one()
    assert note.content == "note v2"
    assert note.updated_at == datetime(2030, 1, 1)


def test_merge_keeps_the_newer_local_note(lib, tmp_path):
    note = _seed(lib, tmp_path)
    MarginaliaService(lib.session).update(note.id, content="edited here")
    older = _note_rec(content="stale", updated_at="2024-06-01T00:00:00Z")
    stats = import_arkiv(lib, _bundle(tmp_path, [older]), merge=True)
    assert stats["marginalia_updated"] == 0
    assert lib.session.query(Marginalia).one().content == "edited here"


def test_merge_never_erases_or_restores(lib, tmp_path):
    """C21: an empty bundle field does not clear a local value, links are
    unioned, and a local archive is not undone."""
    note = _seed(lib, tmp_path)
    other = Book(unique_id="u2", title="Other")
    lib.session.add(other)
    lib.session.commit()
    note.books.append(other)
    note.category = "kept"
    note.archived_at = datetime(2025, 1, 1)
    lib.session.commit()
    newer = _note_rec(content="v3", category="", book_uris=["book-memex://book/u1"],
                      updated_at="2030-01-01T00:00:00Z")
    import_arkiv(lib, _bundle(tmp_path, [newer]), merge=True)
    note = lib.session.query(Marginalia).one()
    assert note.content == "v3"
    assert note.category == "kept"
    assert sorted(b.unique_id for b in note.books) == ["u1", "u2"]
    assert note.archived_at == datetime(2025, 1, 1)


def test_merge_can_archive_a_note(lib, tmp_path):
    _seed(lib, tmp_path)
    newer = _note_rec(updated_at="2030-01-01T00:00:00Z", archived_at="2030-01-01T00:00:00Z")
    import_arkiv(lib, _bundle(tmp_path, [newer]), merge=True)
    assert lib.session.query(Marginalia).one().archived_at == datetime(2030, 1, 1)


def test_merge_takes_the_newer_book_fields_and_keeps_personal_data(lib, tmp_path):
    import_arkiv(lib, _bundle(tmp_path, [_book_rec()], "seed.jsonl"))
    book = lib.session.query(Book).one()
    lib.session.add(PersonalMetadata(book_id=book.id, rating=5, personal_tags=["mine"]))
    lib.session.commit()
    newer = _book_rec(title="Zebra Stripes, 2nd ed.", description="",
                      updated_at="2031-01-01T00:00:00Z")
    stats = import_arkiv(lib, _bundle(tmp_path, [newer]), merge=True)
    assert stats["books_updated"] == 1
    book = lib.session.query(Book).one()
    assert book.title == "Zebra Stripes, 2nd ed."
    assert book.personal.rating == 5 and book.personal.personal_tags == ["mine"]
    assert [b.unique_id for b in lib.search('"2nd"')] == ["u1"]   # FTS follows


def test_merge_finishes_an_open_reading_session(lib, tmp_path):
    import_arkiv(lib, _bundle(tmp_path, [_book_rec()], "seed.jsonl"))
    open_rec = {"kind": "reading", "uuid": "r1", "book_uri": "book-memex://book/u1",
                "start_time": "2024-01-01T10:00:00Z"}
    import_arkiv(lib, _bundle(tmp_path, [open_rec], "open.jsonl"))
    closed = dict(open_rec, end_time="2024-01-01T11:00:00Z", pages_read=12)
    stats = import_arkiv(lib, _bundle(tmp_path, [closed]), merge=True)
    assert stats["reading_updated"] == 1
    rs = lib.session.query(ReadingSession).one()
    assert rs.end_time == datetime(2024, 1, 1, 11) and rs.pages_read == 12


# --- orphan targets and aliases (B15, B16) --------------------------------


def test_a_note_about_an_unknown_book_keeps_its_target(lib, tmp_path):
    stats = import_arkiv(lib, _bundle(tmp_path, [_note_rec(book_uris=["book-memex://book/zz"])]))
    assert stats["marginalia_orphan_targets"] == 1
    note = lib.session.query(Marginalia).one()
    assert note.books == [] and note.target_uris == ["book-memex://book/zz"]
    # the book arrives later: the note is linked to it
    import_arkiv(lib, _bundle(tmp_path, [_book_rec("zz")], "later.jsonl"))
    lib.session.expire_all()
    note = lib.session.query(Marginalia).one()
    assert [b.unique_id for b in note.books] == ["zz"] and not note.orphan_book_uris


def test_a_note_about_a_merged_away_book_links_to_the_survivor(lib, tmp_path):
    a = Book(unique_id="a", title="A")
    b = Book(unique_id="b", title="B")
    lib.session.add_all([a, b])
    lib.session.commit()
    lib.merge_books(b.id, [a.id])
    import_arkiv(lib, _bundle(tmp_path, [_note_rec(book_uris=["book-memex://book/a"])]))
    note = lib.session.query(Marginalia).one()
    assert [x.unique_id for x in note.books] == ["b"]


# --- authored data survives (C21) -----------------------------------------


def test_reimporting_its_own_bundle_keeps_authored_data(lib, tmp_path):
    seed = [_book_rec(), _note_rec(content="authored")]
    import_arkiv(lib, _bundle(tmp_path, seed, "seed.jsonl"))
    book = lib.session.query(Book).one()
    lib.session.add(PersonalMetadata(book_id=book.id, rating=4, reading_status="read"))
    note = lib.session.query(Marginalia).one()
    note.content = "authored, then edited"
    lib.session.commit()
    for merge in (False, True):
        import_arkiv(lib, _bundle(tmp_path, seed, f"again-{merge}.jsonl"), merge=merge)
        lib.session.expire_all()
        assert lib.session.query(Marginalia).one().content == "authored, then edited"
        book = lib.session.query(Book).one()
        assert (book.personal.rating, book.personal.reading_status) == (4, "read")


# --- the exporter's side of the round trip (merge of tracks A and B) -------


def test_exported_bundle_keeps_both_isbns_and_session_edit_times(lib, tmp_path):
    from book_memex.exports.arkiv import export_arkiv

    book = Book(unique_id="two-isbns", title="Two ISBNs")
    book.identifiers = [Identifier(scheme="isbn", value="222"),
                        Identifier(scheme="isbn", value="111")]
    lib.session.add(book)
    lib.session.flush()
    lib.session.add(ReadingSession(book_id=book.id, start_time=datetime(2024, 1, 1, 10),
                                   end_time=datetime(2024, 1, 1, 11), pages_read=3))
    lib.session.commit()

    out = tmp_path / "bundle"
    export_arkiv(lib, out)
    records = [json.loads(line) for line in (out / "records.jsonl").read_text().splitlines()]
    book_rec = next(r for r in records if r.get("kind") == "book")
    meta = book_rec.get("metadata", book_rec)
    assert meta["identifiers"] == [{"scheme": "isbn", "value": "111"},
                                   {"scheme": "isbn", "value": "222"}]
    reading = next(r for r in records if r.get("kind") == "reading"
                   or r.get("metadata", {}).get("kind") == "reading")
    assert (reading.get("metadata", reading))["updated_at"]

    other = Library.open(tmp_path / "other")
    try:
        import_arkiv(other, out)
        values = sorted(i.value for i in other.session.query(Identifier).all())
        assert values == ["111", "222"]
        assert other.session.query(ReadingSession).count() == 1
    finally:
        other.close()
