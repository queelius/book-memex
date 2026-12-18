"""The MCP server and a read-only Library.open do not load the extraction
stack (audit 2026-12-17, book-A-P2).

Before the fix, ``import book_memex.mcp.server`` pulled PyMuPDF, pypdf,
ebooklib, BeautifulSoup and Pillow through ``Library`` -> ``ImportService``
-> ``TextExtractionService``: about 2.9 s and 128 MB RSS at load 23, versus
about 2.4 s and 75 MB after (measured on the same machine). The server
never imports a book file.
"""

import subprocess
import sys
import textwrap

HEAVY = ("fitz", "pymupdf", "pypdf", "bs4", "ebooklib", "PIL",
         "book_memex.services.import_service",
         "book_memex.services.content_extraction.pdf",
         "book_memex.services.content_extraction.epub")


def _loaded_after(code: str) -> set:
    out = subprocess.run(
        [sys.executable, "-c", code + "\nimport sys\nprint('\\n'.join(sys.modules))"],
        capture_output=True, text=True, check=True,
    ).stdout
    return set(out.split())


def test_mcp_server_and_open_are_light(tmp_path):
    code = textwrap.dedent(f"""
        from book_memex.library_db import Library
        from book_memex.mcp.server import create_mcp_server
        lib = Library.open({str(tmp_path / 'lib')!r})
        create_mcp_server(lib)
        lib.stats()
        lib.close()
    """)
    loaded = _loaded_after(code)
    assert not {m for m in HEAVY if m in loaded}


def test_services_package_resolves_lazily():
    import book_memex.services as services

    assert "ImportService" in dir(services)
    from book_memex.services.import_service import ImportService
    assert services.ImportService is ImportService


def test_default_extractors_register_on_first_use():
    from book_memex.services.content_extraction import get_extractor

    assert get_extractor("epub").version.startswith("epub")
    assert get_extractor("PDF").version.startswith("pdf")
