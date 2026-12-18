"""What the CLI writes to a terminal and to stdout (closure D15).

Two rules, both about values that come from the archive or its sources
(book metadata is read from third-party files):

* A human-facing line shows such a value inert: no raw C0 control (other
  than tab, and newline in a body view), DEL, C1 control or, in a
  single-line field, bidi override, and no rich markup read out of it.
* A machine format (JSON, BibTeX, YAML, markdown export) reaches stdout
  byte-exact: not through rich, which read ``[...]`` as markup and wrapped
  long lines at 80 columns (a wrapped JSON string is invalid JSON).

All fixtures are synthetic.
"""

import json

import pytest
from typer.testing import CliRunner

from book_memex.cli import app
from book_memex.library_db import Library

runner = CliRunner()

# An erase-screen CSI, an OSC 52 clipboard write ended by BEL, a one-byte C1
# CSI (0x9b), a right-to-left override, an embedded newline, rich markup and
# an unmatched closing tag (which raised MarkupError and turned a display
# into exit 1).
HOSTILE = (
    "Evil\x1b[2J\x1b]52;c;SGVsbG8=\x07\x9b31m\u202eTxt\nForged "
    "[bold]b[/bold] [/green]"
)
LONG = " ".join(["word"] * 60)


@pytest.fixture
def hostile_lib(tmp_path):
    """A library whose one book carries HOSTILE in every text field."""
    path = tmp_path / "lib"
    src = tmp_path / "src.txt"
    src.write_text("synthetic content")
    lib = Library.open(path)
    try:
        book = lib.add_book(
            src,
            {
                "title": HOSTILE,
                "creators": ["Author " + HOSTILE],
                "subjects": ["Subject " + HOSTILE],
                "publisher": "Publisher " + HOSTILE,
                "language": "en",
                "description": "Description " + HOSTILE + " " + LONG,
            },
            extract_text=False,
            extract_cover=False,
        )
        book_id = book.id
        lib.add_review(book_id, content="Review " + HOSTILE + " " + LONG, title="Head " + HOSTILE)
        lib.add_marginalia(
            book_ids=[book_id], content="Note " + HOSTILE + " " + LONG,
            highlighted_text="Passage " + HOSTILE, category="cat " + HOSTILE,
        )
        from book_memex.views import ViewService

        ViewService(lib.session).create(
            "hostile-view", definition={"select": "all"}, description="View " + HOSTILE,
        )
        lib.session.commit()
    finally:
        lib.close()
    return path, book_id


# --- machine formats: verbatim ---------------------------------------------


class TestMachineFormatsVerbatim:
    def test_book_info_json_parses_and_keeps_every_value(self, hostile_lib):
        path, book_id = hostile_lib
        r = runner.invoke(app, ["book", "info", str(book_id), str(path), "--format", "json"])
        assert r.exit_code == 0, r.output
        data = json.loads(r.stdout)
        assert data["title"] == HOSTILE
        assert data["description"] == "Description " + HOSTILE + " " + LONG
        assert data["publisher"] == "Publisher " + HOSTILE
        # json.dumps escapes the controls itself: JSON output is not altered.
        assert "\\u001b[2J" in r.stdout and "\ufffd" not in r.stdout

    @pytest.mark.parametrize("fmt, name", [("json", "book.json"), ("bibtex", "book.bib")])
    def test_book_export_stdout_is_the_file(self, hostile_lib, tmp_path, fmt, name):
        path, book_id = hostile_lib
        out = tmp_path / name
        r_file = runner.invoke(app, ["book", "export", str(book_id), str(path), "-f", fmt, "-o", str(out)])
        assert r_file.exit_code == 0, r_file.output
        r = runner.invoke(app, ["book", "export", str(book_id), str(path), "-f", fmt])
        assert r.exit_code == 0, r.output
        assert r.stdout == out.read_text() + "\n"
        if fmt == "json":
            assert json.loads(r.stdout)["title"] == HOSTILE

    def test_view_export_stdout_is_the_file(self, hostile_lib, tmp_path):
        path, _ = hostile_lib
        out = tmp_path / "view.yaml"
        r_file = runner.invoke(app, ["view", "export", "hostile-view", "-L", str(path), "-o", str(out)])
        assert r_file.exit_code == 0, r_file.output
        r = runner.invoke(app, ["view", "export", "hostile-view", "-L", str(path)])
        assert r.exit_code == 0, r.output
        assert r.stdout == out.read_text()

    def test_note_export_stdout_is_the_file(self, hostile_lib, tmp_path):
        path, book_id = hostile_lib
        out = tmp_path / "notes.md"
        r_file = runner.invoke(app, ["note", "export", str(book_id), str(path), "-o", str(out)])
        assert r_file.exit_code == 0, r_file.output
        r = runner.invoke(app, ["note", "export", str(book_id), str(path)])
        assert r.exit_code == 0, r.output
        assert r.stdout == out.read_text() + "\n"

    def test_review_list_json_and_markdown_are_verbatim(self, hostile_lib):
        path, book_id = hostile_lib
        r = runner.invoke(app, ["book", "review", "list", str(book_id), str(path), "--format", "json"])
        assert r.exit_code == 0, r.output
        [review] = json.loads(r.stdout)
        assert review["title"] == "Head " + HOSTILE
        assert review["content"] == "Review " + HOSTILE + " " + LONG

        r = runner.invoke(app, ["book", "review", "list", str(book_id), str(path), "--format", "markdown"])
        assert r.exit_code == 0, r.output
        # Not read as markup, not wrapped.
        assert "Review " + HOSTILE + " " + LONG + "\n" in r.stdout
