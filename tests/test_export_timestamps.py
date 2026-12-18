"""Exports write times in the canonical UTC form (contract C17).

``YYYY-MM-DDTHH:MM:SS.ffffffZ``: six fraction digits even when zero, and a
``Z``. Before, exports used ``isoformat()`` on naive UTC values (no zone, and
no fraction when the microseconds were zero), and `export json` stamped
``exported_at`` in local time. Synthetic data only.
"""

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from book_memex.cli import app
from book_memex.db.models import Marginalia, ReadingSession
from book_memex.exports.timestamps import CANONICAL_FORMAT, now_utc_z, utc_z
from book_memex.library_db import Library

runner = CliRunner()
CANON = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")
WHOLE_SECOND = datetime(2026, 3, 4, 5, 6, 7)  # microsecond == 0


def test_utc_z_forms():
    assert utc_z(None) is None
    assert utc_z(WHOLE_SECOND) == "2026-03-04T05:06:07.000000Z"
    aware = datetime(2026, 3, 4, 7, 6, 7, 120000, tzinfo=timezone(timedelta(hours=2)))
    assert utc_z(aware) == "2026-03-04T05:06:07.120000Z"
    assert CANON.match(now_utc_z())
    assert CANONICAL_FORMAT == "%Y-%m-%dT%H:%M:%S.%fZ"


@pytest.fixture
def lib_path(tmp_path):
    path = tmp_path / "lib"
    lib = Library.open(path)
    try:
        src = tmp_path / "a.txt"
        src.write_text("synthetic")
        book = lib.add_book(src, {"title": "Timed", "creators": ["A"], "language": "en"},
                            extract_text=False, extract_cover=False)
        book.created_at = WHOLE_SECOND
        m = Marginalia(content="timed note", created_at=WHOLE_SECOND)
        m.books = [book]
        lib.session.add(m)
        lib.session.add(ReadingSession(book_id=book.id, start_time=WHOLE_SECOND,
                                       end_time=WHOLE_SECOND))
        lib.session.commit()
    finally:
        lib.close()
    return path


def _run(args):
    r = runner.invoke(app, [str(a) for a in args])
    assert r.exit_code == 0, r.output


def test_arkiv_records_and_schema(lib_path, tmp_path):
    out = tmp_path / "bundle"
    _run(["export", "arkiv", lib_path, out])
    records = [json.loads(line) for line in (out / "records.jsonl").read_text().splitlines()]
    seen = 0
    for rec in records:
        for key in ("created_at", "updated_at", "start_time", "end_time"):
            if rec.get(key) is not None:
                assert CANON.match(rec[key]), (key, rec[key])
                seen += 1
    assert seen >= 5
    book = next(r for r in records if r["kind"] == "book")
    assert book["created_at"] == "2026-03-04T05:06:07.000000Z"
    schema = yaml.safe_load((out / "schema.yaml").read_text())
    assert CANON.match(schema["exported_at"])


def test_arkiv_round_trip_keeps_times(lib_path, tmp_path):
    out = tmp_path / "bundle"
    _run(["export", "arkiv", lib_path, out])
    fresh = tmp_path / "fresh"
    _run(["lib", "init", fresh])
    _run(["import", "arkiv", fresh, out])
    conn = sqlite3.connect(fresh / "library.db")
    try:
        (start,) = conn.execute("SELECT start_time FROM reading_sessions").fetchone()
    finally:
        conn.close()
    assert start.startswith("2026-03-04 05:06:07")


def test_export_json(lib_path, tmp_path):
    out = tmp_path / "lib.json"
    _run(["export", "json", lib_path, out])
    data = json.loads(out.read_text())
    assert CANON.match(data["exported_at"])
    book = data["books"][0]
    assert book["created_at"] == "2026-03-04T05:06:07.000000Z"
    assert CANON.match(book["marginalia"][0]["created_at"])


def test_export_echo(lib_path, tmp_path):
    out = tmp_path / "echo"
    _run(["export", "echo", lib_path, out, "--no-db"])
    rows = [json.loads(line) for line in (out / "books.jsonl").read_text().splitlines()]
    assert rows[0]["added_at"] == "2026-03-04T05:06:07.000000Z"


def test_export_html_app_db(lib_path, tmp_path):
    from book_memex.exports.html_app import _build_export_db

    lib = Library.open(lib_path)
    try:
        db_bytes = _build_export_db(lib)
    finally:
        lib.close()
    db_file = tmp_path / "export.db"
    db_file.write_bytes(db_bytes)
    conn = sqlite3.connect(db_file)
    try:
        values = [v for (v,) in conn.execute(
            "SELECT created_at FROM books UNION ALL SELECT created_at FROM marginalia "
            "UNION ALL SELECT start_time FROM reading_sessions")]
    finally:
        conn.close()
    assert values and all(CANON.match(v) for v in values), values
