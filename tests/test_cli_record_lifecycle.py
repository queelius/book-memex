"""`book-memex archive <uri> [--hard]` and `book-memex restore <uri>`: the CLI
twins of MCP archive_record / restore_record, for books, notes and reading
sessions (closure 2026-12-18). Before them the CLI had no hard delete for
notes or reading sessions, and the MCP refusal had nothing to point at.
Synthetic data only.
"""
from __future__ import annotations

import json
import re

import pytest
from typer.testing import CliRunner

from book_memex.cli import app
from book_memex.db.models import Book, Marginalia, ReadingSession
from book_memex.library_db import Library
from book_memex.services.marginalia_service import MarginaliaService
from book_memex.services.reading_session_service import ReadingSessionService

runner = CliRunner()

HOSTILE = "x'; touch pwned; $(touch pwned2)\nrm -rf ~ #"


@pytest.fixture
def seeded(tmp_path):
    path = tmp_path / "lib"
    lib = Library.open(path)
    book = Book(unique_id="book-1", title="One")
    lib.session.add(book)
    lib.session.commit()
    note = MarginaliaService(lib.session).create(content="a note", book_ids=[book.id])
    rs = ReadingSessionService(lib.session).start(book.id)
    uris = {"book": book.uri, "note": note.uri, "reading": rs.uri}
    lib.close()
    return path, uris


def _row(path, model, uri):
    lib = Library.open(path)
    try:
        ident = uri.rsplit("/", 1)[1]
        column = model.unique_id if model is Book else model.uuid
        row = lib.session.query(model).filter(column == ident).first()
        return None if row is None else {"archived_at": row.archived_at}
    finally:
        lib.close()


def _tombstones(path):
    lib = Library.open(path)
    try:
        from sqlalchemy import text
        return [r[0] for r in lib.session.execute(text("SELECT uri FROM tombstones"))]
    finally:
        lib.close()


@pytest.mark.parametrize("kind, model", [
    ("note", Marginalia), ("reading", ReadingSession), ("book", Book),
])
def test_archive_then_restore(seeded, kind, model):
    path, uris = seeded
    r = runner.invoke(app, ["archive", uris[kind], str(path)])
    assert r.exit_code == 0, r.output
    assert "`book-memex restore <uri>`" in r.output
    assert _row(path, model, uris[kind])["archived_at"] is not None

    r = runner.invoke(app, ["restore", uris[kind], str(path), "--json"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.stdout) == {"uri": uris[kind], "archived_at": None}
    assert _row(path, model, uris[kind])["archived_at"] is None


def test_archive_keeps_the_first_archive_time(seeded):
    path, uris = seeded
    first = json.loads(runner.invoke(app, ["archive", uris["note"], str(path), "--json"]).stdout)
    again = json.loads(runner.invoke(app, ["archive", uris["note"], str(path), "--json"]).stdout)
    assert first["archived_at"] == again["archived_at"]
    assert first["archived_at"].endswith("Z")


@pytest.mark.parametrize("kind, model", [("note", Marginalia), ("reading", ReadingSession)])
def test_hard_delete_of_notes_and_sessions(seeded, kind, model):
    path, uris = seeded
    r = runner.invoke(app, ["archive", "--hard", "-y", uris[kind], str(path), "--json"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.stdout) == {"uri": uris[kind], "deleted": True}
    assert _row(path, model, uris[kind]) is None
    assert uris[kind] in _tombstones(path)


def test_hard_delete_asks_first(seeded):
    path, uris = seeded
    r = runner.invoke(app, ["archive", "--hard", uris["book"], str(path)], input="n\n")
    assert r.exit_code == 1
    assert _row(path, Book, uris["book"]) is not None
    r = runner.invoke(app, ["archive", "--hard", uris["book"], str(path)], input="y\n")
    assert r.exit_code == 0, r.output
    assert _row(path, Book, uris["book"]) is None
    assert uris["book"] in _tombstones(path)


def test_missing_record(seeded):
    path, _ = seeded
    missing = "book-memex://marginalia/no-such-note"
    r = runner.invoke(app, ["archive", missing, str(path)])
    assert r.exit_code == 1
    assert "no record with URI" in r.stderr
    r = runner.invoke(app, ["restore", missing, str(path), "--json"])
    assert r.exit_code == 1
    assert json.loads(r.stdout) == {"status": "not_found", "uri": missing}


@pytest.mark.parametrize("uri", [
    HOSTILE,
    "book-memex://shelf/" + HOSTILE,
    "book-memex://marginalia/" + HOSTILE,
])
def test_hostile_uris_are_refused_without_echoing_them_into_a_command(seeded, uri):
    path, _ = seeded
    r = runner.invoke(app, ["archive", "--hard", "-y", uri, str(path)])
    assert r.exit_code in (1, 2)
    assert r.stdout == ""
    for command in re.findall(r"`([^`]*)`", r.stderr):
        assert "pwned" not in command and "$(" not in command and ";" not in command
    # one line per message: the value is shown with repr, newline escaped
    assert len([line for line in r.stderr.splitlines() if line.strip()]) == 1, r.stderr
    assert not list(path.parent.glob("pwned*"))
