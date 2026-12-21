"""CLI startup does not import the heavy stack (audit book-B-P3).

Before the fix, `import book_memex.cli` loaded SQLAlchemy, PyMuPDF, pypdf
and BeautifulSoup through `book_memex/__init__.py`, so `book-memex --help`
took about 1 s and 114 MB.
"""

import subprocess
import sys

HEAVY = ("sqlalchemy", "fitz", "pymupdf", "pypdf", "bs4", "book_memex.library_db",
         "book_memex.services", "fastapi", "rich")


def _modules_after(code: str) -> set:
    out = subprocess.run(
        [sys.executable, "-c", code + "\nimport sys\nprint('\\n'.join(sys.modules))"],
        capture_output=True, text=True, check=True,
    ).stdout
    return set(out.split())


def test_cli_import_is_light():
    loaded = _modules_after("import book_memex.cli")
    assert not {m for m in HEAVY if m in loaded}


def test_help_is_light():
    loaded = _modules_after(
        "import sys\nfrom book_memex.cli import app\nsys.argv = ['book-memex', '--help']\n"
        "try:\n    app()\nexcept SystemExit:\n    pass")
    assert not {m for m in HEAVY if m in loaded}


def test_lazy_package_attributes():
    import book_memex
    from book_memex.library_db import Library

    assert book_memex.Library is Library
    assert "Library" in dir(book_memex) and "__version__" in dir(book_memex)
    assert isinstance(book_memex.__version__, str) and book_memex.__version__
    try:
        book_memex.no_such_name
    except AttributeError as exc:
        assert "no_such_name" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected AttributeError")
