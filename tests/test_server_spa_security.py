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
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from book_memex import server
from book_memex.server import app, get_web_interface

STATIC = Path(server.__file__).resolve().parent / "server" / "static"


@pytest.fixture(scope="module")
def page():
    return get_web_interface()


@pytest.fixture(scope="module")
def app_js():
    return (STATIC / "app.js").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def spa(page, app_js):
    """Everything the browser runs: the page, its script and its styles."""
    return page + app_js + (STATIC / "app.css").read_text(encoding="utf-8")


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
    # No inline code may run or apply (Wave 2: the SPA moved to static files).
    directives = dict(d.strip().split(" ", 1) for d in csp.split(";") if d.strip())
    assert directives["script-src"] == "'self'"
    assert directives["style-src"] == "'self'"
    assert "unsafe" not in csp


def test_page_has_no_inline_code(page):
    assert "<script>" not in page and "<style" not in page
    assert re.findall(r"<script\b[^>]*>", page) == ['<script src="/static/app.js">']
    assert not re.search(r"\son[a-z]+\s*=", page)
    assert 'style="' not in page


def test_script_builds_no_inline_handlers_or_styles(app_js):
    """Markup built in app.js would be blocked by the CSP: none may carry an
    inline handler or style attribute, or select elements by one."""
    assert not re.search(r"\son[a-z]+\s*=\s*[\"'\\]", app_js)
    assert 'style="' not in app_js
    assert not re.search(r"\[on[a-z]+[*^$|~]?=", app_js)


def _keys(app_js, table):
    block = app_js[app_js.index(f"const {table} = {{"):]
    block = block[:block.index("};")]
    return set(re.findall(r"^\s*(\w+)(?=\s*[:,])", block, re.M)) | set(
        re.findall(r"(\w+)(?=,|\s*$)", block.split("{", 1)[1]))


@pytest.mark.parametrize("attr,table", [
    ("data-action", "CLICK_ACTIONS"),
    ("data-submit", "SUBMIT_ACTIONS"),
    ("data-change", "CHANGE_ACTIONS"),
])
def test_every_delegated_action_is_defined(spa, app_js, attr, table):
    used = set(re.findall(attr + r'="(\w+)"', spa))
    assert used, attr
    assert used <= _keys(app_js, table), used - _keys(app_js, table)


def test_static_assets_are_served(tmp_path):
    from book_memex.library_db import Library

    lib = Library.open(tmp_path / "lib")
    try:
        server.set_library(lib)
        client = TestClient(app)
        js = client.get("/static/app.js")
        css = client.get("/static/app.css")
    finally:
        lib.close()
    assert js.status_code == 200 and "javascript" in js.headers["content-type"]
    assert "CLICK_ACTIONS" in js.text
    assert css.status_code == 200 and css.headers["content-type"].startswith("text/css")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_app_js_parses():
    out = subprocess.run(["node", "--check", str(STATIC / "app.js")],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr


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
