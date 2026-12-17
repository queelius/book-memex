"""Script-block and markup escaping for HTML exports (audit book-B-B4)."""

import json
import re

import pytest

from book_memex.exports.html_safety import escape_html, json_for_script

BREAKOUT = "Nice</script><script>window.__pwned=1</script>"


def test_json_for_script_round_trips_and_hides_markup():
    obj = {"title": BREAKOUT, "amp": "a & b", "ls": "x\u2028y\u2029z"}
    encoded = json_for_script(obj)
    assert "</script" not in encoded
    assert "<" not in encoded and ">" not in encoded and "&" not in encoded
    assert "\u2028" not in encoded and "\u2029" not in encoded
    assert json.loads(encoded) == obj


def test_escape_html_covers_attribute_quotes():
    assert escape_html('"><img onerror=x>\'') == "&quot;&gt;&lt;img onerror=x&gt;&#x27;"
    assert escape_html(None) == ""


def _scripts(page: str):
    return re.findall(r"<script[^>]*>(.*?)</script>", page, flags=re.S)


def test_export_html_title_cannot_break_out_of_script(tmp_path):
    from book_memex.exports.html_library import _generate_html_template

    books = [{
        "id": 1, "title": BREAKOUT, "language": "en<img src=x onerror=alert(1)>",
        "authors": [], "subjects": [], "files": [], "identifiers": [],
        "marginalia": [], "personal": {},
    }]
    stats = {"total_books": 1, "total_authors": 0, "total_subjects": 0,
             "total_series": 0, "languages": ["en<img src=x onerror=alert(1)>"],
             "formats": []}
    nav = {"authors": [BREAKOUT], "subjects": [], "series": [], "views": []}
    views = [{"name": "v'); alert(1); ('", "description": "", "book_ids": [1]}]
    page = _generate_html_template(books, stats, nav, base_url="</script>", views=views)

    assert BREAKOUT not in page
    assert "window.__pwned" in page  # present, but only as escaped JSON data
    # The data line stays inside one script element.
    data_script = [s for s in _scripts(page) if "const BOOKS" in s]
    assert len(data_script) == 1
    assert "\\u003c/script\\u003e" in data_script[0]
    # View names no longer go into a JS string inside an onclick attribute.
    assert "setViewFilter('${" not in page
    assert "setViewFilter(this.dataset.view)" in page


def test_export_html_end_to_end(tmp_path):
    """The real exporter path (book rows -> page) escapes metadata too."""
    from book_memex.exports.html_library import export_to_html
    from book_memex.library_db import Library

    lib = Library.open(tmp_path / "lib")
    try:
        src = tmp_path / "x.txt"
        src.write_text("synthetic")
        lib.add_book(src, {"title": BREAKOUT, "creators": ["A"], "language": "en"},
                     extract_text=False, extract_cover=False)
        out = tmp_path / "out.html"
        export_to_html(lib.get_all_books(), out)
        page = out.read_text()
    finally:
        lib.close()
    assert BREAKOUT not in page
    assert page.count("</script>") == len(_scripts(page))
