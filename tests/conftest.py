"""Shared fixtures for book-memex tests."""

import shutil

import pytest
from pathlib import Path
from sqlalchemy import event
from sqlalchemy.engine import Engine


# Test speed (audit 2026-12-17, book-A-P7). The suite was fsync-bound: every
# commit of the rollback journal waited on the disk, and creating a library
# (create_all, 12 registered migrations, the heavy steps, each its own
# committed transaction) took 3-4 s under load. Two test-only measures:
#
# * every SQLAlchemy connection in the test process runs with
#   ``synchronous=OFF`` (no fsync; a crash would only lose temp data);
# * a new library is created once per session through the real code path,
#   and later "fresh" libraries start from a byte copy of that template
#   ``library.db``. Opening the copy still runs the whole open path
#   (prepare_schema finds everything applied).
#
# Production code is unchanged by both.
@event.listens_for(Engine, "connect")
def _no_fsync_in_tests(dbapi_conn, connection_record):
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA synchronous=OFF")
    cursor.close()


@pytest.fixture(scope="session", autouse=True)
def _library_db_template(tmp_path_factory):
    """Serve new libraries from a template ``library.db`` (see above)."""
    from book_memex import library_db
    from book_memex.db import session as db_session

    original = db_session.open_database
    template_dir = tmp_path_factory.mktemp("library-template")
    original(template_dir).dispose()
    template = template_dir / "library.db"

    def open_database(library_path, echo=False):
        library_path = Path(library_path)
        target = library_path / "library.db"
        if not target.exists():
            library_path.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(template, target)
        return original(library_path, echo=echo)

    db_session.open_database = open_database
    library_db.open_database = open_database
    try:
        yield template
    finally:
        db_session.open_database = original
        library_db.open_database = original


@pytest.fixture(autouse=True)
def _admit_testclient_host():
    """Admit Starlette TestClient's default ``Host: testserver``.

    The web server's request guard (book_memex.web_security) only accepts
    loopback host names, to stop DNS rebinding. Tests that exercise the guard
    itself send explicit Host headers.
    """
    try:
        from book_memex import server
    except ImportError:  # server extra (fastapi) not installed
        yield
        return
    server.guard_config.extra_hosts.add("testserver")
    try:
        yield
    finally:
        server.guard_config.extra_hosts.discard("testserver")


@pytest.fixture
def sample_epub(tmp_path):
    """A 3-chapter EPUB constructed in-memory for extractor tests."""
    from ebooklib import epub

    book = epub.EpubBook()
    book.set_identifier("test-epub-phase2")
    book.set_title("Phase 2 Sample")
    book.set_language("en")
    book.add_author("Test Author")

    chapters = []
    for i, (title, body) in enumerate([
        ("Intro", "<h1>Intro</h1><p>The quick brown fox jumps.</p>"),
        ("Bayesian Primer", "<h1>Bayesian Primer</h1><p>Priors meet likelihoods.</p>"),
        ("Conclusion", "<h1>Conclusion</h1><p>Thus concludes the sample.</p>"),
    ]):
        c = epub.EpubHtml(
            title=title,
            file_name=f"chap{i+1}.xhtml",
            lang="en",
        )
        c.set_content(
            f'<html xmlns="http://www.w3.org/1999/xhtml">'
            f"<head><title>{title}</title></head>"
            f"<body>{body}</body></html>"
        )
        c.id = f"chap{i+1}"
        book.add_item(c)
        chapters.append(c)

    book.toc = tuple(chapters)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav", *chapters]

    out = tmp_path / "sample.epub"
    epub.write_epub(str(out), book)
    return out


@pytest.fixture
def sample_pdf(tmp_path):
    """A 3-page PDF constructed with reportlab for extractor tests."""
    try:
        from reportlab.pdfgen import canvas
    except ImportError:
        pytest.skip("reportlab not installed; PDF fixture unavailable")

    out = tmp_path / "sample.pdf"
    c = canvas.Canvas(str(out))
    for body in [
        "Page one quick brown fox.",
        "Page two Bayesian inference.",
        "Page three the conclusion.",
    ]:
        c.drawString(72, 720, body)
        c.showPage()
    c.save()
    return out
