"""
book-memex - A powerful eBook metadata management tool with SQLAlchemy + SQLite backend.

Renamed from ebk. The `ebk` CLI entrypoint is retained as a deprecation shim.

Main API:
    from book_memex.library_db import Library
    from pathlib import Path

    # Open or create a library
    lib = Library.open(Path("/path/to/library"))

    # Add a book
    book = lib.add_book(
        Path("book.pdf"),
        metadata={"title": "My Book", "creators": ["Author"]},
        extract_text=True
    )

    # Search with full-text search
    results = lib.search("python programming", limit=50)

    # Query with fluent API
    results = (lib.query()
        .filter_by_language("en")
        .filter_by_author("Knuth")
        .limit(20)
        .all())

    # Always close when done
    lib.close()
"""

# `Library` and `__version__` are resolved on first use (audit book-B-P3).
# Importing Library eagerly pulled SQLAlchemy, PyMuPDF, pypdf and
# BeautifulSoup into every process that touched the package, so
# `book-memex --help` paid about 0.6 s before doing anything.
import importlib as _importlib

_LAZY = {"Library": ".library_db"}


def _read_version() -> str:
    # importlib.metadata reads the installed dist-info, so a shadow package
    # under tests/ cannot hide the real version (workspace convention C10).
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("book-memex")
    except PackageNotFoundError:
        return "unknown"


def __getattr__(name):
    if name == "__version__":
        value = _read_version()
    elif name in _LAZY:
        value = getattr(_importlib.import_module(_LAZY[name], __name__), name)
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(_LAZY) | {"__version__"})


__all__ = ["Library"]
