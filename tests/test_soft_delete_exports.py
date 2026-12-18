"""Soft-deleted books must not leak through views and exports (audit book-B-B6, B1).

Synthetic library: a public book (favorite), a secret book that gets
soft-deleted, and notes / reading sessions pointing at both. Sentinel strings
make leaks easy to spot.
"""

import json
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from book_memex.cli import app
from book_memex.library_db import Library
from book_memex.services.marginalia_service import MarginaliaService
from book_memex.services.reading_session_service import ReadingSessionService

runner = CliRunner()

SECRET_TITLE = "SENTINEL-SECRET-TITLE"
PRIVATE_NOTE = "SENTINEL-NOTE-ON-SECRET-BOOK"
ARCHIVED_NOTE = "SENTINEL-ARCHIVED-NOTE"
CROSS_NOTE = "cross-book note public+secret"
COLLECTION_NOTE = "collection-level wishlist note"


@pytest.fixture
def lib_with_secret(tmp_path):
    lib = Library.open(tmp_path / "lib")
    ids = {}
    for key, title in (("public", "Public Book"), ("secret", SECRET_TITLE)):
        src = tmp_path / f"{key}.txt"
        src.write_text(f"synthetic text for {key}")
        book = lib.add_book(
            src,
            {"title": title, "creators": [f"{key} author"], "language": "en"},
            extract_text=False,
            extract_cover=False,
        )
        ids[key] = book.id
    lib.set_favorite(ids["public"], True)
    lib.set_favorite(ids["secret"], True)

    ms = MarginaliaService(lib.session)
    ms.create(content=PRIVATE_NOTE, book_ids=[ids["secret"]])
    archived = ms.create(content=ARCHIVED_NOTE, book_ids=[ids["public"]])
    ms.archive(archived)
    ms.create(content=CROSS_NOTE, book_ids=[ids["public"], ids["secret"]])
    ms.create(content=COLLECTION_NOTE, book_ids=None)
    lib.session.commit()

    rss = ReadingSessionService(lib.session)
    rss.start(book_id=ids["secret"])
    rss.start(book_id=ids["public"])
    lib.session.commit()

    secret_uid = lib.get_book(ids["secret"]).unique_id
    public_uid = lib.get_book(ids["public"]).unique_id
    lib.delete_book(ids["secret"])  # soft delete

    yield lib, ids, {"secret": secret_uid, "public": public_uid}
    lib.close()


# --- views -----------------------------------------------------------------


@pytest.mark.parametrize(
    "definition",
    [
        {"select": "all"},
        {"select": {"filter": {"favorite": True}}},
        {"select": {"filter": {"language": "en"}}},
        {"select": {"filter": {"not": {"language": "fr"}}}},
        {"select": {"sql": "SELECT id FROM books"}},
    ],
)
def test_view_selectors_exclude_archived(lib_with_secret, definition):
    from book_memex.views.dsl import ViewEvaluator

    lib, ids, _ = lib_with_secret
    got = {tb.book.id for tb in ViewEvaluator(lib.session).evaluate(definition)}
    assert got == {ids["public"]}


def test_view_id_selectors_exclude_archived(lib_with_secret):
    from book_memex.views.dsl import ViewEvaluator

    lib, ids, _ = lib_with_secret
    ev = ViewEvaluator(lib.session)
    assert ev.evaluate({"select": {"id": ids["secret"]}}) == []
    got = ev.evaluate({"select": {"ids": [ids["secret"], ids["public"]]}})
    assert [tb.book.id for tb in got] == [ids["public"]]


def test_builtin_views_exclude_archived(lib_with_secret):
    from book_memex.views import ViewService

    lib, ids, _ = lib_with_secret
    svc = ViewService(lib.session)
    for name in ("all", "favorites", "recent"):
        assert [tb.book.id for tb in svc.evaluate(name)] == [ids["public"]], name


# --- html-app (publication) ------------------------------------------------


def test_html_app_drops_notes_and_sessions_of_archived_books(lib_with_secret, tmp_path):
    from book_memex.exports.html_app import _build_export_db

    lib, ids, uids = lib_with_secret
    db = tmp_path / "app.db"
    db.write_bytes(_build_export_db(lib))
    conn = sqlite3.connect(db)
    try:
        titles = [r[0] for r in conn.execute("SELECT title FROM books")]
        notes = {
            r[0]: (json.loads(r[1]) if r[1] else [], r[2])
            for r in conn.execute(
                "SELECT content, book_unique_ids_json, scope FROM marginalia"
            )
        }
        session_uids = [r[0] for r in conn.execute("SELECT book_unique_id FROM reading_sessions")]
        dump = "\n".join(conn.iterdump())
    finally:
        conn.close()

    assert titles == ["Public Book"]
    assert PRIVATE_NOTE not in notes
    assert ARCHIVED_NOTE not in notes
    assert notes[CROSS_NOTE] == ([uids["public"]], "book_note")
    assert notes[COLLECTION_NOTE] == ([], "collection_note")
    assert session_uids == [uids["public"]]
    for sentinel in (SECRET_TITLE, PRIVATE_NOTE, ARCHIVED_NOTE, uids["secret"]):
        assert sentinel not in dump


# --- arkiv (interchange) ---------------------------------------------------


def test_arkiv_keeps_notes_but_strips_archived_book_refs(lib_with_secret, tmp_path):
    from book_memex.exports.arkiv import export_arkiv

    lib, ids, uids = lib_with_secret
    out = tmp_path / "bundle"
    export_arkiv(lib, out)
    text = (out / "records.jsonl").read_text()
    records = [json.loads(line) for line in text.splitlines() if line.strip()]

    books = [r for r in records if r["kind"] == "book"]
    notes = {r["content"]: r for r in records if r["kind"] == "marginalia"}
    readings = [r for r in records if r["kind"] == "reading"]

    assert [b["title"] for b in books] == ["Public Book"]
    # Authored text survives; the archived book reference does not.
    assert notes[PRIVATE_NOTE]["book_uris"] == []
    assert notes[PRIVATE_NOTE]["scope"] == "collection_note"
    assert notes[CROSS_NOTE]["book_uris"] == [f"book-memex://book/{uids['public']}"]
    assert notes[CROSS_NOTE]["scope"] == "book_note"
    assert notes[COLLECTION_NOTE]["book_uris"] == []
    assert ARCHIVED_NOTE not in notes
    assert [r["book_uri"] for r in readings] == [f"book-memex://book/{uids['public']}"]
    assert uids["secret"] not in text
    assert SECRET_TITLE not in text


# --- export json / html via the CLI ----------------------------------------


@pytest.mark.parametrize("extra", [[], ["--view", "all"], ["--view", "favorites"]])
def test_export_json_excludes_archived(lib_with_secret, tmp_path, extra):
    lib, ids, uids = lib_with_secret
    out = tmp_path / "out.json"
    r = runner.invoke(app, ["export", "json", str(lib.library_path), str(out), *extra])
    assert r.exit_code == 0, r.output
    text = out.read_text()
    data = json.loads(text)
    assert [b["title"] for b in data["books"]] == ["Public Book"]
    for sentinel in (SECRET_TITLE, ARCHIVED_NOTE, PRIVATE_NOTE):
        assert sentinel not in text


def test_export_html_strips_archived_book_ids(lib_with_secret, tmp_path):
    lib, ids, uids = lib_with_secret
    out = tmp_path / "lib.html"
    r = runner.invoke(
        app, ["export", "html", str(lib.library_path), str(out), "--no-files"]
    )
    assert r.exit_code == 0, r.output
    page = out.read_text()
    assert SECRET_TITLE not in page
    assert PRIVATE_NOTE not in page
    assert ARCHIVED_NOTE not in page
    assert f'"book_ids": [{ids["secret"]}' not in page
    assert f', {ids["secret"]}]' not in page


# --- export echo (book-B-B1) -----------------------------------------------


def test_echo_view_never_ships_database(lib_with_secret, tmp_path):
    lib, ids, uids = lib_with_secret
    out = tmp_path / "echo-view"
    r = runner.invoke(
        app, ["export", "echo", str(lib.library_path), str(out), "--view", "favorites"]
    )
    assert r.exit_code == 0, r.output
    assert not (out / "library.db").exists()
    lines = (out / "books.jsonl").read_text().splitlines()
    assert [json.loads(l)["title"] for l in lines] == ["Public Book"]
    for f in out.rglob("*"):
        if f.is_file():
            assert SECRET_TITLE.encode() not in f.read_bytes(), f

    out2 = tmp_path / "echo-view-db"
    r = runner.invoke(
        app,
        ["export", "echo", str(lib.library_path), str(out2), "--view", "favorites", "--db"],
    )
    assert r.exit_code == 0, r.output
    assert "--db ignored with --view" in r.output
    assert not (out2 / "library.db").exists()


def test_echo_db_is_an_opt_in_recovery_snapshot(lib_with_secret, tmp_path):
    """The default echo bundle is a publication with no database; --db adds
    a consistent full snapshot and the README calls the bundle private
    (contract C20, review B-R3)."""
    lib, ids, uids = lib_with_secret
    out = tmp_path / "echo-default"
    r = runner.invoke(app, ["export", "echo", str(lib.library_path), str(out)])
    assert r.exit_code == 0, r.output
    assert not (out / "library.db").exists()
    readme = (out / "README.md").read_text()
    assert "Profile: publication" in readme and "recovery" not in readme

    out2 = tmp_path / "echo-db"
    r = runner.invoke(app, ["export", "echo", str(lib.library_path), str(out2), "--db"])
    assert r.exit_code == 0, r.output
    assert "do not publish" in r.stderr
    snap = out2 / "library.db"
    assert snap.exists()
    conn = sqlite3.connect(snap)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM books").fetchone()[0] == 2
    finally:
        conn.close()
    readme = (out2 / "README.md").read_text()
    assert "Profile: recovery (private)" in readme
    assert not list(out2.glob("*.partial*"))

    out3 = tmp_path / "echo-nodb"
    r = runner.invoke(app, ["export", "echo", str(lib.library_path), str(out3), "--no-db"])
    assert r.exit_code == 0, r.output
    assert not (out3 / "library.db").exists()
