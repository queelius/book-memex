"""Publication and interchange exports leak nothing archived (contract C20).

Every export command a person might share is built over one synthetic
library with unique sentinels planted in rows that must stay out (an
archived book and everything only it reaches, archived notes and sessions,
the host path of the library) and controls planted in rows that must be
published. arkiv.kit.testing scans every byte of the output: files, gzip and
zip members, base64 payloads, and every cell and FTS term of any SQLite DB.
"""

from datetime import datetime

import pytest
from arkiv.kit.testing import assert_no_sentinels, assert_sentinels_present, new_sentinel
from typer.testing import CliRunner

from book_memex.cli import app
from book_memex.db.models import Marginalia, ReadingSession
from book_memex.library_db import Library

runner = CliRunner()
WHEN = datetime(2026, 1, 1)


class Planted:
    def __init__(self):
        self.private = {}
        self.control = {}

    def p(self, label):
        token = new_sentinel()
        self.private[token] = label
        return token

    def c(self, label):
        token = new_sentinel()
        self.control[token] = label
        return token

    def check(self, out, *, allow=(), controls=None):
        """No private sentinel (except labels in ``allow``) anywhere under
        ``out``; every control (or the named subset) present."""
        assert_no_sentinels(out, {t: l for t, l in self.private.items() if l not in allow})
        wanted = {t: l for t, l in self.control.items() if controls is None or l in controls}
        assert_sentinels_present(out, wanted)


@pytest.fixture
def planted(tmp_path):
    s = Planted()
    # The library's host path must not appear in a publication either.
    lib_path = tmp_path / f"lib-{s.p('library host path')}"
    lib = Library.open(lib_path)
    try:
        src_a = tmp_path / "a.txt"
        src_a.write_text("public synthetic text")
        src_b = tmp_path / "b.txt"
        src_b.write_text("archived synthetic text")
        a = lib.add_book(src_a, {
            "title": s.c("active title"), "creators": ["Shared Author"],
            "subjects": ["Shared Subject"], "language": "en",
        }, extract_text=False, extract_cover=False)
        b = lib.add_book(src_b, {
            "title": s.p("archived title"),
            "creators": [s.p("author only on archived book")],
            "subjects": [s.p("subject only on archived book")],
            "publisher": s.p("archived publisher"),
            "description": s.p("archived description"),
            "language": "en",
        }, extract_text=False, extract_cover=False)
        sess = lib.session

        def note(content, books, archived=False):
            m = Marginalia(content=content)
            m.books = books
            if archived:
                m.archived_at = WHEN
            sess.add(m)

        note(s.c("active note"), [a])
        note(s.p("archived note on active book"), [a], archived=True)
        note(s.p("note on archived book"), [b])
        sess.add(ReadingSession(book_id=b.id, start_time=WHEN,
                                start_anchor={"cfi": s.p("session on archived book")}))
        sess.add(ReadingSession(book_id=a.id, start_time=WHEN, archived_at=WHEN,
                                start_anchor={"cfi": s.p("archived session")}))
        sess.add(ReadingSession(book_id=a.id, start_time=WHEN,
                                start_anchor={"cfi": "epubcfi(/6/2)"}))
        sess.flush()
        b.archived_at = WHEN
        sess.commit()
    finally:
        lib.close()
    return s, lib_path


def _run(args):
    r = runner.invoke(app, [str(a) for a in args])
    assert r.exit_code == 0, r.output
    return r


def test_html_app_export(planted, tmp_path):
    s, lib = planted
    out = tmp_path / "site"
    out.mkdir()
    _run(["export", "html-app", lib, out / "library.html"])
    s.check(out)


@pytest.mark.parametrize("extra", [[], ["--view", "all"]])
def test_html_export(planted, tmp_path, extra):
    s, lib = planted
    out = tmp_path / "html"
    out.mkdir()
    _run(["export", "html", lib, out / "index.html", "--no-files", *extra])
    s.check(out)


@pytest.mark.parametrize("extra", [[], ["--view", "all"], ["--no-db"]])
def test_echo_export(planted, tmp_path, extra):
    """Echo publishes books, not notes. The default invocation is a
    publication too (review B-R3): only --db, a recovery opt-in, ships the
    database, and with --view it never does."""
    s, lib = planted
    out = tmp_path / "echo"
    _run(["export", "echo", lib, out, *extra])
    s.check(out, controls={"active title"})


def test_opds_export(planted, tmp_path):
    s, lib = planted
    out = tmp_path / "opds"
    out.mkdir()
    _run(["export", "opds", lib, out / "catalog.xml"])
    s.check(out, controls={"active title"})


@pytest.mark.parametrize("name", ["bundle", "bundle.zip", "bundle.tar.gz"])
def test_arkiv_interchange_export(planted, tmp_path, name):
    """Interchange carries active records only (C20). A note is a record of
    its own: an active note on an archived book stays, with the archived
    book's URI stripped (book-B-B6), so its text is allowed here."""
    s, lib = planted
    out = tmp_path / "arkiv"
    out.mkdir()
    _run(["export", "arkiv", lib, out / name])
    s.check(out, allow={"note on archived book"})
