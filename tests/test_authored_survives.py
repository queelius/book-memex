"""Authored data survives re-import, arkiv merge and restore (contract C21).

Driven through the CLI, the way a person or the daily jobs run it. Authored
here means: a title the person set, tags, a rating, a note, and the archive
state of a note. Synthetic data only.
"""

import sqlite3
from datetime import datetime

import pytest
from typer.testing import CliRunner

from book_memex.cli import app
from book_memex.library_db import Library

runner = CliRunner()


def _run(*args):
    r = runner.invoke(app, [str(a) for a in args])
    assert r.exit_code == 0, r.output
    return r


def _snapshot(lib_path):
    conn = sqlite3.connect(lib_path / "library.db")
    try:
        books = conn.execute(
            "SELECT unique_id, title, archived_at FROM books ORDER BY unique_id").fetchall()
        tags = conn.execute(
            "SELECT b.unique_id, t.path FROM book_tags bt JOIN books b ON b.id = bt.book_id "
            "JOIN tags t ON t.id = bt.tag_id ORDER BY 1, 2").fetchall()
        ratings = conn.execute(
            "SELECT b.unique_id, p.rating, p.personal_tags FROM personal_metadata p "
            "JOIN books b ON b.id = p.book_id ORDER BY 1").fetchall()
        notes = conn.execute(
            "SELECT uuid, content, archived_at IS NOT NULL FROM marginalia ORDER BY uuid").fetchall()
    finally:
        conn.close()
    return {"books": books, "tags": tags, "ratings": ratings, "notes": notes}


@pytest.fixture
def authored(tmp_path):
    lib_path = tmp_path / "lib"
    src = tmp_path / "source.txt"
    src.write_text("synthetic book text for a re-import test")
    _run("lib", "init", lib_path)
    _run("import", "add", src, lib_path, "--title", "Imported Title",
         "--no-auto-metadata", "--no-text", "--no-cover")
    _run("book", "edit", 1, lib_path, "--title", "My Own Title")
    _run("tag", "add", 1, "shelf/keep", lib_path)
    _run("book", "tag", 1, lib_path, "--tags", "personal-tag")
    _run("book", "rate", 1, lib_path, "--rating", "4")
    _run("note", "add", 1, lib_path, "--content", "kept note")
    _run("note", "add", 1, lib_path, "--content", "archived note")
    lib = Library.open(lib_path)
    try:
        from book_memex.db.models import Marginalia
        m = lib.session.query(Marginalia).filter_by(content="archived note").one()
        m.archived_at = datetime(2026, 1, 1)
        lib.session.commit()
    finally:
        lib.close()
    before = _snapshot(lib_path)
    assert before["books"][0][1] == "My Own Title"
    assert before["tags"] and before["ratings"][0][1] == 4
    assert "personal-tag" in before["ratings"][0][2]
    assert sorted(n[2] for n in before["notes"]) == [0, 1]
    return lib_path, src, before


def test_reimport_same_file_keeps_authored_data(authored):
    lib_path, src, before = authored
    r = _run("import", "add", src, lib_path, "--title", "Imported Title",
             "--no-auto-metadata", "--no-text", "--no-cover")
    assert "duplicate" in r.output.lower() or "already" in r.output.lower()
    assert _snapshot(lib_path) == before


def test_arkiv_merge_keeps_authored_data(authored, tmp_path):
    lib_path, _src, before = authored
    bundle = tmp_path / "bundle.zip"
    _run("export", "arkiv", lib_path, bundle)
    _run("import", "arkiv", lib_path, bundle, "--merge")
    after = _snapshot(lib_path)
    assert after["books"] == before["books"]
    assert after["tags"] == before["tags"] and after["ratings"] == before["ratings"]
    # The archived note stays archived (a merge never clears archived_at),
    # and no note is duplicated.
    assert after["notes"] == before["notes"]


def test_backup_restore_keeps_authored_data(authored, tmp_path):
    lib_path, _src, before = authored
    backup = tmp_path / "backup.tar.gz"
    _run("lib", "backup", lib_path, "--output", backup)
    restored = tmp_path / "restored"
    _run("lib", "restore", backup, restored)
    assert _snapshot(restored) == before
