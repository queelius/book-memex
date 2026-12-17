"""Stored-XSS hardening of the `book-memex serve` SPA (audit book-B-B3).

EPUB `dc:description` / `dc:language` and other metadata reach the SPA
through the REST API. The SPA must escape every metadata value it puts into
markup, must not build JavaScript strings from view names inside attributes,
and the page must carry a restrictive Content-Security-Policy.
"""

import json
import re
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from book_memex import server
from book_memex.server import app, get_web_interface


@pytest.fixture(scope="module")
def spa():
    return get_web_interface()


def test_root_sends_csp(tmp_path):
    from book_memex.library_db import Library

    lib = Library.open(tmp_path / "lib")
    try:
        server.set_library(lib)
        resp = TestClient(app).get("/")
    finally:
        lib.close()
    assert resp.status_code == 200
    csp = resp.headers["content-security-policy"]
    for directive in (
        "default-src 'self'",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "frame-ancestors 'none'",
        "form-action 'self'",
    ):
        assert directive in csp
    assert "http:" not in csp and "https:" not in csp and "*" not in csp
    assert resp.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize(
    "sink",
    [
        "+ book.description +",
        "+ book.authors.join(', ') +",
        "+ book.publisher)",
        "+ book.publication_date)",
        "+ book.language.toUpperCase())",
        "+ book.language.toUpperCase() +",
        "+ book.reading_status)",
        "+ f.format.toUpperCase() +",
        "+ book.publication_date +",
        "onclick=\"setViewFilter('${",
    ],
)
def test_raw_metadata_sinks_are_gone(spa, sink):
    assert sink not in spa


def test_description_goes_through_sanitizer(spa):
    assert "sanitizeDescription(book.description)" in spa
    assert "function sanitizeDescription" in spa


def _extract_js_function(source: str, name: str) -> str:
    start = source.index(f"function {name}(")
    depth = 0
    for i in range(source.index("{", start), len(source)):
        if source[i] == "{":
            depth += 1
        elif source[i] == "}":
            depth -= 1
            if depth == 0:
                return source[start:i + 1]
    raise AssertionError(f"unterminated function {name}")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_escape_html_escapes_attribute_quotes(spa):
    fn = _extract_js_function(spa, "escapeHtml")
    payloads = ['"><img src=x onerror=alert(1)>', "x' onmouseover='alert(1)", None, 3.5]
    script = fn + "\nconsole.log(JSON.stringify(%s.map(escapeHtml)));" % json.dumps(payloads)
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    escaped = json.loads(out.stdout)
    assert escaped[0] == "&quot;&gt;&lt;img src=x onerror=alert(1)&gt;"
    assert escaped[1] == "x&#39; onmouseover=&#39;alert(1)"
    assert escaped[2] == ""
    assert escaped[3] == "3.5"
    for value in escaped:
        assert not re.search(r"[<>\"']", value)
