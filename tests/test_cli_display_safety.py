"""What the CLI writes to a terminal and to stdout (closure D15).

Two rules, both about values that come from the archive or its sources
(book metadata is read from third-party files):

* A human-facing line shows such a value inert: no raw C0 control (other
  than tab, and newline in a body view), DEL, C1 control or, in a
  single-line field, bidi override, and no rich markup read out of it.
* A machine format (JSON, BibTeX, YAML, markdown export) reaches stdout
  byte-exact: not through rich, which read ``[...]`` as markup and wrapped
  long lines at 80 columns (a wrapped JSON string is invalid JSON). It
  goes through ``cli._emit``, which shows it cleaned when stdout is a
  terminal (D15b); ``-o`` files and pipes keep every byte.

All fixtures are synthetic.
"""

import io
import json
import logging
import re

import pytest
from rich.console import Console
from rich.table import Table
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
        src2 = tmp_path / "src2.txt"
        src2.write_text("other synthetic content")
        lib.add_book(
            src2, {"title": "Second " + HOSTILE, "creators": ["Other " + HOSTILE],
                   "language": "fr\x1b[2J\x9b\u202e\nForged"},
            extract_text=False, extract_cover=False,
        )
        lib.add_review(book_id, content="Review " + HOSTILE + " " + LONG, title="Head " + HOSTILE)
        lib.add_marginalia(
            book_ids=[book_id], content="Note " + HOSTILE + " " + LONG,
            highlighted_text="Passage " + HOSTILE, category="cat " + HOSTILE,
        )
        from book_memex.services.tag_service import TagService
        from book_memex.views import ViewService

        tag = TagService(lib.session).add_tag_to_book(book, "Tag " + HOSTILE)
        tag.description = "Tagdesc " + HOSTILE
        ViewService(lib.session).create(
            "hostile-view", definition={"select": "all"}, description="View " + HOSTILE,
        )
        lib.session.commit()
        lib.add_to_queue(book_id)
    finally:
        lib.close()
    return path, book_id


# Raw C0 (except TAB and LF), DEL and C1; bidi embeddings, overrides, isolates.
RAW_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
BIDI = re.compile("[\u202a-\u202e\u2066-\u2069]")


# What a single-line command shows of a hostile value once neutralized: a
# title (its bidi override and its newline replaced) or, for `query stats`,
# the second book's language.
TITLE_SHOWN = "31m\ufffdTxt\ufffdForged"
LANGUAGE_SHOWN = "fr\ufffd[2J\ufffd\ufffd\ufffdForged"


def assert_one_line(text: str) -> None:
    """Every hostile value stayed on its own line, shown in full."""
    assert TITLE_SHOWN in text or LANGUAGE_SHOWN in text, text
    assert "Txt\n" not in text and "\u202e\n" not in text
    # The text after the newline never starts a line of its own (a table
    # row's borders and padding aside).
    forged = [line for line in text.splitlines()
              if line.lstrip(" \u2502\u2503|").startswith("Forged")]
    assert not forged, forged


def assert_inert(text: str, *, body: bool = False, replaced: bool = True) -> None:
    """No raw control in ``text``; no bidi control unless a body view kept it."""
    assert not RAW_CONTROL.search(text), sorted(set(RAW_CONTROL.findall(text)))
    if not body:
        assert not BIDI.search(text), sorted(set(BIDI.findall(text)))
    if replaced:
        # The hostile value was shown (neutralized), not dropped.
        assert "\ufffd" in text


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


# --- machine formats on an interactive terminal (review F3) -------------------

# Each prints a machine format to stdout. json.dumps (ensure_ascii=False)
# passes C1 and bidi controls; BibTeX, CSV and markdown pass everything.
MACHINE_COMMANDS = [
    ["book", "export", "{id}", "{path}"],
    ["book", "export", "{id}", "{path}", "-f", "bibtex"],
    ["book", "export", "{id}", "{path}", "-f", "opds"],
    ["book", "info", "{id}", "{path}", "--format", "json"],
    ["note", "export", "{id}", "{path}"],
    ["note", "export", "{id}", "{path}", "-f", "json"],
    ["book", "review", "list", "{id}", "{path}", "--format", "markdown"],
    ["book", "review", "list", "{id}", "{path}", "--format", "json"],
    ["query", "sql", "SELECT title, publisher FROM books", "{path}", "--format", "json"],
    ["query", "sql", "SELECT title, publisher FROM books", "{path}", "--format", "csv"],
    ["view", "export", "hostile-view", "-L", "{path}"],
]


class TestMachineFormatsOnATerminal:
    @pytest.mark.parametrize("template", MACHINE_COMMANDS,
                             ids=lambda t: " ".join(a for a in t if "{" not in a))
    def test_terminal_sees_controls_replaced_pipe_sees_the_bytes(
        self, hostile_lib, tmp_path, monkeypatch, template,
    ):
        from book_memex import cli
        from book_memex._display import clean_block

        path, book_id = hostile_lib
        argv = _argv(template, path, book_id, tmp_path)
        piped = runner.invoke(app, argv)
        assert piped.exit_code == 0, piped.output
        monkeypatch.setattr(cli, "_on_terminal", lambda stream: True)
        tty = runner.invoke(app, argv)
        assert tty.exit_code == 0, tty.output
        assert not RAW_CONTROL.search(tty.stdout), sorted(set(RAW_CONTROL.findall(tty.stdout)))
        assert not BIDI.search(tty.stdout), sorted(set(BIDI.findall(tty.stdout)))
        # The only difference is the cleaning: the pipe keeps every byte.
        assert tty.stdout == clean_block(piped.stdout)

    def test_emit_asks_the_stream_itself(self, monkeypatch):
        import sys

        from book_memex import cli
        from book_memex._display import clean_block

        class Tty(io.StringIO):
            def isatty(self):
                return True

        class Closed(io.StringIO):
            def isatty(self):
                raise ValueError("I/O operation on closed file")

        for stream, expected in ((Tty(), clean_block(HOSTILE) + "\n"),
                                 (io.StringIO(), HOSTILE + "\n")):
            monkeypatch.setattr(sys, "stdout", stream)
            cli._emit(HOSTILE)
            assert stream.getvalue() == expected
        assert cli._on_terminal(Closed()) is False
        assert cli._on_terminal(object()) is False

    @pytest.mark.skipif(not hasattr(__import__("os"), "openpty"), reason="needs a pty")
    def test_book_export_on_a_real_pseudo_terminal(self, hostile_lib, tmp_path):
        import os
        import subprocess
        import sys

        path, book_id = hostile_lib
        master, slave = os.openpty()
        env = {**os.environ, "COLUMNS": "200", "HOME": str(tmp_path),
               "XDG_CONFIG_HOME": str(tmp_path / ".config")}
        proc = subprocess.Popen(
            [sys.executable, "-c",
             "import sys; from book_memex.cli import run; "
             "sys.argv = ['book-memex'] + sys.argv[1:]; run()",
             "book", "export", str(book_id), str(path)],
            stdout=slave, stderr=subprocess.PIPE, env=env, cwd=tmp_path,
        )
        os.close(slave)
        chunks = []
        while True:
            try:
                chunk = os.read(master, 65536)
            except OSError:  # EIO once the child closed the terminal
                break
            if not chunk:
                break
            chunks.append(chunk)
        os.close(master)
        err = proc.stderr.read().decode()
        proc.stderr.close()
        assert proc.wait(timeout=120) == 0, err
        # The terminal's line discipline turns each LF into CRLF.
        out = b"".join(chunks).decode("utf-8").replace("\r\n", "\n")
        assert not RAW_CONTROL.search(out), sorted(set(RAW_CONTROL.findall(out)))
        assert not BIDI.search(out), sorted(set(BIDI.findall(out)))
        assert "31m\ufffdTxt" in out


# --- the helper -------------------------------------------------------------


class TestDisplayHelper:
    def test_clean_single_line_neutralizes_every_terminal_control(self):
        from book_memex._display import clean

        out = clean("a\x1b[2J\x07\x00\x7f\x9b\x85\u202e\u2066\nb\tc\r\n")
        assert out == "a\ufffd[2J\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd\ufffdb\tc\ufffd\ufffd"
        assert clean(None) == "None" and clean(3) == "3"

    def test_clean_multiline_keeps_newlines_and_bidi(self):
        from book_memex._display import clean

        assert clean("a\r\nb\nc\x1b\u202e", multiline=True) == "a\nb\nc\ufffd\u202e"

    def test_safe_escapes_markup_after_cleaning(self):
        from book_memex._display import safe

        assert safe("[/green] [bold]x\x1b") == "\\[/green] \\[bold]x\ufffd"

    def test_hardened_console_is_a_backstop(self):
        """A value printed without safe() (a missed site, a traceback)."""
        from book_memex._display import harden

        buf = io.StringIO()
        console = harden(Console(file=buf, width=200))
        table = Table()
        table.add_column("x")
        table.add_row(HOSTILE.replace("[", "("))
        console.print(HOSTILE.replace("[", "("))
        console.print(table)
        assert not RAW_CONTROL.search(buf.getvalue())
        # A plain hardened console leaves bidi to the call sites (a body
        # view keeps it); the traceback console replaces it too.
        assert BIDI.search(buf.getvalue())
        buf = io.StringIO()
        harden(Console(file=buf, width=200), bidi=True).print(HOSTILE.replace("[", "("))
        out = buf.getvalue()
        assert not RAW_CONTROL.search(out) and not BIDI.search(out)
        assert "31m\ufffdTxt\nForged" in out

    def test_clean_block_keeps_lines_and_tabs_only(self):
        from book_memex._display import clean_block

        assert clean_block("a\r\nb\x1b\u202e\u2069\tc\x85\x7f\rd\n") == (
            "a\nb\ufffd\ufffd\ufffd\tc\ufffd\ufffd\ufffdd\n"
        )
        assert clean_block(3) == "3"

    def test_log_handler_cleans_messages_and_tracebacks(self):
        from book_memex._display import TerminalSafeRichHandler, harden

        buf = io.StringIO()
        handler = TerminalSafeRichHandler(
            console=harden(Console(file=buf, width=200)), rich_tracebacks=True,
        )
        log = logging.getLogger("book_memex.test_display")
        log.addHandler(handler)
        log.propagate = False
        try:
            try:
                raise ValueError("bad title " + HOSTILE)
            except ValueError:
                log.exception("Failed to import %s", HOSTILE)
        finally:
            log.removeHandler(handler)
        out = buf.getvalue()
        assert "Failed to import" in out and "bad title" in out
        assert not RAW_CONTROL.search(out)
        # The message is one line: the embedded newline did not forge another.
        assert not BIDI.search(out.split("Traceback")[0])


# --- human-facing CLI output: inert -------------------------------------------


def _other_id(path, book_id):
    import sqlite3

    conn = sqlite3.connect(path / "library.db")
    try:
        return conn.execute("SELECT id FROM books WHERE id != ?", (book_id,)).fetchone()[0]
    finally:
        conn.close()


# argv templates; {path}, {id}, {other} and {out} are filled in per test.
SINGLE_LINE_COMMANDS = [
    ["query", "list", "{path}"],
    ["query", "search", "Evil", "{path}"],
    ["query", "stats", "{path}"],
    ["query", "sql", "SELECT title, publisher FROM books", "{path}"],
    ["book", "status", "{id}", "{path}"],
    ["book", "progress", "{id}", "{path}"],
    ["book", "rate", "{id}", "{path}", "--rating", "4"],
    ["book", "favorite", "{id}", "{path}"],
    ["book", "tag", "{id}", "{path}", "--tags", "x"],
    ["book", "similar", "{id}", "{path}", "--mode", "metadata"],
    ["book", "merge", "{id}", "{other}", "{path}", "--dry-run"],
    ["book", "bulk-edit", "{path}", "--ids", "{id}", "--language", "en", "--dry-run"],
    ["tag", "list", "{path}"],
    ["tag", "tree", "{path}"],
    ["tag", "stats", "{path}"],
    ["queue", "list", "{path}"],
    ["queue", "next", "{path}"],
    ["view", "list", "-L", "{path}"],
    ["view", "show", "hostile-view", "-L", "{path}"],
]
# Body views (a description, a note, a review, a YAML definition) keep their
# newlines and bidi controls; the YAML escapes its own newlines.
BODY_COMMANDS = [
    (["book", "info", "{id}", "{path}"], True),
    (["book", "review", "list", "{id}", "{path}"], True),
    (["book", "review", "show", "1", "{path}"], True),
    (["note", "list", "{id}", "{path}"], True),
    (["view", "show", "hostile-view", "-L", "{path}", "--definition"], False),
]


def _argv(template, path, book_id, tmp_path):
    values = {"path": str(path), "id": str(book_id), "other": str(_other_id(path, book_id)),
              "out": str(tmp_path / "out")}
    return [arg.format(**values) for arg in template]


class TestHumanOutputIsInert:
    @pytest.mark.parametrize("template", SINGLE_LINE_COMMANDS, ids=lambda t: " ".join(t[:3]))
    def test_single_line_fields(self, hostile_lib, tmp_path, template):
        path, book_id = hostile_lib
        # Wide enough that no cell is cut before the value's bidi override
        # and newline: at 80 columns a truncated title hid both (review F4).
        r = runner.invoke(app, _argv(template, path, book_id, tmp_path), env={"COLUMNS": "200"})
        assert r.exit_code == 0, r.output
        assert_inert(r.output)
        assert_one_line(r.output)

    @pytest.mark.parametrize("template, newline", BODY_COMMANDS, ids=lambda t: " ".join(t[:3]) if isinstance(t, list) else str(t))
    def test_body_views_keep_newlines_only(self, hostile_lib, tmp_path, template, newline):
        path, book_id = hostile_lib
        r = runner.invoke(app, _argv(template, path, book_id, tmp_path), env={"COLUMNS": "200"})
        assert r.exit_code == 0, r.output
        # YAML escapes the controls itself, so nothing is left to replace.
        assert_inert(r.output, body=True, replaced=newline)
        # Markup in the body is shown as written; a body keeps its line break.
        assert "[bold]b[/bold]" in r.output and "[/green]" in r.output
        if newline:
            assert "Txt\nForged [bold]b[/bold] [/green]" in r.output

    def test_title_newline_cannot_forge_a_line(self, hostile_lib):
        path, book_id = hostile_lib
        r = runner.invoke(app, ["book", "status", str(book_id), str(path)], env={"COLUMNS": "200"})
        assert r.exit_code == 0, r.output
        # One line; rich markup in the title printed literally (an
        # unmatched [/green] used to raise MarkupError, exit 1).
        assert r.output.count("\n") == 1, r.output
        assert "Txt\ufffdForged [bold]b[/bold] [/green]" in r.output

    def test_delete_restore_and_queue_messages(self, hostile_lib):
        path, book_id = hostile_lib
        for argv in (
            ["book", "delete", str(book_id), str(path), "-y"],
            ["book", "restore", str(book_id), str(path)],
            ["queue", "move", str(book_id), "1", str(path)],
            ["queue", "remove", str(book_id), str(path)],
            ["queue", "add", str(book_id), str(path)],
        ):
            r = runner.invoke(app, argv)
            assert r.exit_code == 0, (argv, r.output)
            assert_inert(r.output)

    def test_merge_confirmation_prompt(self, hostile_lib):
        path, book_id = hostile_lib
        other = _other_id(path, book_id)
        r = runner.invoke(app, ["book", "merge", str(book_id), str(other), str(path)], input="n\n")
        assert r.exit_code == 0, r.output
        assert "Merge 1 book(s) into" in r.output
        assert_inert(r.output)

    def test_folder_dry_run_names_files_inert(self, hostile_lib, tmp_path):
        path, _ = hostile_lib
        folder = tmp_path / "incoming"
        folder.mkdir()
        (folder / "evil\x1b[2J\x9b\u202e[bold]name.txt").write_text("synthetic")
        r = runner.invoke(app, ["import", "folder", str(folder), str(path), "--dry-run",
                                "--extensions", "txt"])
        assert r.exit_code == 0, r.output
        assert_inert(r.output)
        assert "[bold]name.txt" in r.output

    def test_missing_library_path_is_shown_with_repr(self, tmp_path):
        bad = tmp_path / "no\x9bsuch\u202elib"
        r = runner.invoke(app, ["query", "list", str(bad)])
        assert r.exit_code == 1
        assert not RAW_CONTROL.search(r.output) and not BIDI.search(r.output)
        assert "\\x9b" in r.output and "\\u202e" in r.output


def test_show_path_reprs_every_terminal_control():
    from pathlib import Path

    from book_memex.open_guard import migrate_command, show_path

    assert show_path(Path("/plain/lib")) == "/plain/lib"
    for hostile in ("/a\x9bb", "/a\u202eb", "/a\u2066b", "/a\x7fb", "/a\nb", "/a\tb",
                    "/a\x1b[2Jb", "/a\x85b", "/a\x00b"):
        shown = show_path(Path(hostile))
        assert shown == repr(hostile) and shown.isprintable()
        # Such a path is never pasted into the suggested command (D13).
        assert migrate_command(Path(hostile)) == "book-memex lib migrate <library>"


@pytest.mark.parametrize("name", [
    "My\xa0Books",          # no-break space (macOS writes it in file names)
    "\u672c\u3000\u68da",  # ideographic space between CJK characters
    "\U0001f468\u200d\U0001f4bb lib",  # an emoji ZWJ sequence
    "soft\xadhyphen",
    "zero\u200bwidth",
    "new\U000e01f0plane",   # a code point unassigned in Python's database
])
def test_show_path_keeps_ordinary_unicode_names(name):
    """Only D15's controls make a path a repr; isprintable() also refused
    these, so their `lib migrate` hint lost its copyable path (review F2)."""
    import shlex
    from pathlib import Path

    from book_memex.open_guard import migrate_command, show_path

    path = Path("/home/u") / name
    assert show_path(path) == str(path)
    command = migrate_command(path)
    assert command == f"book-memex lib migrate {shlex.quote(str(path))}"
    assert shlex.split(command)[-1] == str(path)


def test_show_path_and_clean_agree_on_what_a_one_line_field_cannot_hold():
    """open_guard stays stdlib-only, so its set is spelled out: it must be
    _display's single-line set plus tab."""
    from pathlib import Path

    from book_memex._display import clean
    from book_memex.open_guard import show_path

    for cp in range(0x3000):
        ch = chr(cp)
        if 0xD800 <= cp <= 0xDFFF:
            continue
        path = Path("/a" + ch + "b")
        reprd = show_path(path) != str(path)
        assert reprd == (clean(ch) != ch or ch == "\t"), hex(cp)


# --- uncaught exceptions under the console script (review F1) ----------------

# A command added to the real app raises an exception whose message is
# hostile; the entry point is then called as the console script calls it.
_BOOM = '''
import sys
import book_memex.cli as cli

@cli.app.command("boom")
def boom():
    raise ValueError("bad title " + {hostile!r})

sys.argv = ["book-memex", "boom"]
{entry}
'''


@pytest.mark.parametrize("entry", [
    "cli.run()",
    "import book_memex._ebk_alias as alias; alias.main()",
], ids=["book-memex", "ebk"])
def test_uncaught_exception_reaches_stderr_inert(tmp_path, entry):
    """Typer's own excepthook printed the message raw; run() prints it
    through the hardened traceback console instead."""
    import os
    import subprocess
    import sys

    env = {**os.environ, "COLUMNS": "200", "HOME": str(tmp_path),
           "XDG_CONFIG_HOME": str(tmp_path / ".config")}
    env.pop("TYPER_STANDARD_TRACEBACK", None)
    proc = subprocess.run(
        [sys.executable, "-c", _BOOM.format(hostile=HOSTILE, entry=entry)],
        capture_output=True, env=env, cwd=tmp_path, timeout=120,
    )
    err = proc.stderr.decode("utf-8")
    assert proc.returncode == 1, err
    assert "ValueError" in err and "bad title Evil" in err, err
    assert not RAW_CONTROL.search(err), sorted(set(RAW_CONTROL.findall(err)))
    assert not BIDI.search(err), sorted(set(BIDI.findall(err)))
    assert "31m\ufffdTxt" in err
    assert proc.stdout == b""


def test_console_script_is_the_guarded_entry_point():
    import sys
    from pathlib import Path

    if sys.version_info >= (3, 11):
        import tomllib
    else:  # pragma: no cover
        tomllib = pytest.importorskip("tomli")

    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    scripts = tomllib.loads(pyproject.read_text())["project"]["scripts"]
    assert scripts["book-memex"] == "book_memex.cli:run"
    assert scripts["ebk"] == "book_memex._ebk_alias:main"


# --- serve: uvicorn's own log handlers (D15 missed site) ----------------------

# uvicorn's handlers print "Exception in ASGI application" with the
# traceback, bare exceptions, reload notices naming files, and the access
# log; before the filter, an exception message reached stderr raw.
_UVICORN_LOG = '''
import logging
from uvicorn.config import Config, LOGGING_CONFIG
from book_memex._display import terminal_safe_log_config

async def app(scope, receive, send):
    pass

Config(app, log_level="info", log_config=terminal_safe_log_config(LOGGING_CONFIG))
hostile = {hostile!r}
error = logging.getLogger("uvicorn.error")
try:
    raise ValueError("bad title " + hostile)
except ValueError as exc:
    error.error("Exception in ASGI application\\n", exc_info=exc)
error.error(ValueError("bare " + hostile))
error.warning("detected changes in %s. Reloading...", "dir/" + hostile)
logging.getLogger("uvicorn.access").info(
    '%s - "%s %s HTTP/%s" %d', "127.0.0.1:1", "GET", "/x?" + hostile, "1.1", 500,
)
'''


def test_uvicorn_log_records_are_inert(tmp_path):
    import os
    import subprocess
    import sys

    pytest.importorskip("uvicorn")
    env = {**os.environ, "HOME": str(tmp_path)}
    proc = subprocess.run(
        [sys.executable, "-c", _UVICORN_LOG.format(hostile=HOSTILE)],
        capture_output=True, env=env, cwd=tmp_path, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr.decode()
    err, out = proc.stderr.decode("utf-8"), proc.stdout.decode("utf-8")
    for text in (err, out):
        assert not RAW_CONTROL.search(text), sorted(set(RAW_CONTROL.findall(text)))
        assert not BIDI.search(text), sorted(set(BIDI.findall(text)))
    # uvicorn's own layout survives: the traceback follows on the next line.
    assert "ERROR:    Exception in ASGI application\nTraceback" in err
    assert "ValueError: bad title Evil\ufffd[2J" in err
    assert "ERROR:    bare Evil\ufffd" in err and TITLE_SHOWN in err
    assert "detected changes in dir/Evil\ufffd" in err
    assert '127.0.0.1:1 - "GET /x?Evil\ufffd' in out and '" 500' in out


@pytest.mark.parametrize("extra", [[], ["--reload"]], ids=["serve", "serve --reload"])
def test_serve_hands_uvicorn_the_terminal_safe_log_config(tmp_path, monkeypatch, extra):
    uvicorn = pytest.importorskip("uvicorn")
    from uvicorn.config import LOGGING_CONFIG

    from book_memex import server

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "home" / ".config"))
    for var in (server.ENV_SERVE_LIBRARY, server.ENV_SERVE_ALLOW_REMOTE, server.ENV_SERVE_HOST):
        monkeypatch.setenv(var, "placeholder")
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: calls.append(k))
    lib_path = tmp_path / "lib"
    Library.open(lib_path).close()
    try:
        r = runner.invoke(app, ["serve", str(lib_path), "--no-open", *extra])
    finally:
        server.configure_guard()
    assert r.exit_code == 0, r.output
    (kwargs,) = calls
    config = kwargs["log_config"]
    assert config["filters"]["terminal_safe"] == {"()": "book_memex._display.TerminalSafeLogFilter"}
    assert config["handlers"] and all(
        "terminal_safe" in handler["filters"] for handler in config["handlers"].values()
    )
    assert "filters" not in LOGGING_CONFIG  # uvicorn's own mapping is left alone


# --- extractor warnings (D15 missed site) --------------------------------------

# A PDF name can hold any byte (#xx), and pypdf names a duplicated
# dictionary key in its warning: ESC, an OSC 52 clipboard write ended by
# BEL, a UTF-8 C1 CSI and a right-to-left override.
_PDF_KEY = b"/K#1b#5b2J#1b#5d52;c;SGk=#07#c2#9b#e2#80#aeTxt"


def _hostile_pdf(path):
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        + _PDF_KEY + b" 1 " + _PDF_KEY + b" 2 >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    path.write_bytes(out)


@pytest.fixture
def pdf_lib(tmp_path):
    pytest.importorskip("pypdf")
    pdf = tmp_path / "evil.pdf"
    _hostile_pdf(pdf)
    lib = Library.open(tmp_path / "lib")
    try:
        lib.add_book(pdf, {"title": "t", "creators": ["a"]}, extract_text=False, extract_cover=False)
    finally:
        lib.close()
    return tmp_path / "lib"


def test_content_repair_module_prints_pdf_warnings_inert(pdf_lib, tmp_path):
    """`python -m book_memex.services.content_repair` configured no logging,
    so logging's last-resort handler printed pypdf's warning raw."""
    import os
    import subprocess
    import sys

    env = {**os.environ, "HOME": str(tmp_path)}
    proc = subprocess.run(
        [sys.executable, "-m", "book_memex.services.content_repair", str(pdf_lib), "--force"],
        capture_output=True, env=env, cwd=tmp_path, timeout=120,
    )
    err = proc.stderr.decode("utf-8")
    assert proc.returncode == 0, err
    assert "Multiple definitions in dictionary" in err, err
    assert "for key /K\ufffd[2J\ufffd]52;c;SGk=\ufffd\ufffd\ufffdTxt" in err
    # The progress line's own carriage return is the only control left.
    assert not RAW_CONTROL.search(err.replace("\r", "")), sorted(set(RAW_CONTROL.findall(err)))
    assert not BIDI.search(err)
    assert json.loads(proc.stdout)["files_indexed"] == 1


def test_lib_repair_content_prints_pdf_warnings_inert(pdf_lib, tmp_path):
    """The CLI's own log handler cleans the same warning. A subprocess: under
    pytest, root already has handlers, so the CLI's basicConfig is a no-op."""
    import os
    import subprocess
    import sys

    env = {**os.environ, "HOME": str(tmp_path), "COLUMNS": "200",
           "XDG_CONFIG_HOME": str(tmp_path / ".config")}
    proc = subprocess.run(
        [sys.executable, "-c",
         "import sys; from book_memex.cli import run; "
         "sys.argv = ['book-memex'] + sys.argv[1:]; run()",
         "lib", "repair-content", str(pdf_lib), "--force"],
        capture_output=True, env=env, cwd=tmp_path, timeout=120,
    )
    err = proc.stderr.decode("utf-8")
    assert proc.returncode == 0, err
    assert "Multiple definitions in dictionary" in err, err
    assert not RAW_CONTROL.search(err.replace("\r", "")), sorted(set(RAW_CONTROL.findall(err)))
    assert not BIDI.search(err)
    assert json.loads(proc.stdout)["files_indexed"] == 1


# --- the config file (D15 missed site) -----------------------------------------


def test_config_warnings_and_paths_are_inert(tmp_path, monkeypatch, capsys):
    """The load warning echoes the file's own keys; the config home is
    whatever XDG_CONFIG_HOME names."""
    from book_memex import config as config_module

    home = tmp_path / "x\x1b[2J\x9b\u202e"
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    path = home / "book-memex" / "config.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"server": {"\x1b[2J\x9b\u202eevil\nForged": 1}}))

    assert config_module.load_config() == config_module.EBKConfig()
    err = capsys.readouterr().err
    assert "unexpected keyword argument" in err and "\ufffdevil\ufffdForged" in err
    assert not RAW_CONTROL.search(err) and not BIDI.search(err)

    path.unlink()
    config_module.ensure_config_exists()
    config_module.save_config(config_module.EBKConfig())
    out = capsys.readouterr().out
    # ensure_config_exists saves (one line) and says so (another).
    assert out.count("x\ufffd[2J\ufffd\ufffd") == 3, out
    assert not RAW_CONTROL.search(out) and not BIDI.search(out)
    assert json.loads(path.read_text()) == config_module.EBKConfig().to_dict()


# --- every stdout write goes through one function (D15b) -----------------------

# The ASCII-only outputs (json.dumps with ensure_ascii): _emit leaves them
# alone on a terminal and in a pipe alike, and json.loads gives the value
# back. Checked by patching _on_terminal True and leaving it False (the
# CliRunner's stdout is no terminal).


def _piped_and_on_a_terminal(monkeypatch, argv, *, exit_code=0):
    from book_memex import cli

    piped = runner.invoke(app, argv)
    assert piped.exit_code == exit_code, piped.output
    with monkeypatch.context() as m:
        m.setattr(cli, "_on_terminal", lambda stream: True)
        tty = runner.invoke(app, argv)
    assert tty.exit_code == exit_code, tty.output
    return piped.stdout, tty.stdout


def _assert_ascii_and_unchanged(piped: str, tty: str) -> None:
    assert piped.isascii(), piped
    assert not RAW_CONTROL.search(piped) and not BIDI.search(piped)
    assert tty == piped


def test_book_similar_json_is_ascii_on_a_terminal_and_in_a_pipe(hostile_lib, monkeypatch):
    from book_memex.library_db import Library as _Library

    path, book_id = hostile_lib
    # The TF-IDF scorer needs a larger corpus than two books; the output
    # path is what is under test.
    monkeypatch.setattr(
        _Library, "find_similar",
        lambda self, bid, **kw: [(b, 0.5) for b in self.get_all_books() if b.id != bid],
    )
    piped, tty = _piped_and_on_a_terminal(
        monkeypatch, ["book", "similar", str(book_id), str(path), "--format", "json"])
    _assert_ascii_and_unchanged(piped, tty)
    [entry] = json.loads(piped)
    assert entry["title"] == "Second " + HOSTILE


@pytest.mark.parametrize("command", [["restore"], ["archive"], ["archive", "--hard", "-y"]])
def test_record_json_echoes_a_hostile_uri_inert(hostile_lib, monkeypatch, command):
    """The not-found report echoes the URI as given on the command line."""
    path, _ = hostile_lib
    uri = "book-memex://book/x" + HOSTILE.replace("\n", "")
    piped, tty = _piped_and_on_a_terminal(
        monkeypatch, [*command, uri, str(path), "--json"], exit_code=1)
    _assert_ascii_and_unchanged(piped, tty)
    assert json.loads(piped) == {"status": "not_found", "uri": uri}


@pytest.mark.parametrize("command", [["archive"], ["restore"]])
def test_record_json_result_is_ascii(hostile_lib, monkeypatch, command):
    path, book_id = hostile_lib
    lib = Library.open(path)
    try:
        uri = lib.get_book(book_id).uri
    finally:
        lib.close()
    from book_memex import cli

    with monkeypatch.context() as m:
        m.setattr(cli, "_on_terminal", lambda stream: True)
        tty = runner.invoke(app, [*command, uri, str(path), "--json"])
    assert tty.exit_code == 0, tty.output
    assert tty.stdout.isascii() and json.loads(tty.stdout)["uri"] == uri


HOSTILE_REPORT = {
    "files_total": 1,
    "problems": [{"file_id": 1, "book_id": 1, "format": HOSTILE, "status": "missing_file"}],
    "snapshot": "/backups/" + HOSTILE,
}


def test_lib_repair_content_report_is_ascii(hostile_lib, monkeypatch):
    from book_memex.services import content_repair

    path, _ = hostile_lib
    monkeypatch.setattr(content_repair, "run_repair_command", lambda *a, **kw: HOSTILE_REPORT)
    piped, tty = _piped_and_on_a_terminal(monkeypatch, ["lib", "repair-content", str(path)])
    _assert_ascii_and_unchanged(piped, tty)
    assert json.loads(piped) == HOSTILE_REPORT


def test_content_repair_module_report_is_ascii(tmp_path, monkeypatch):
    """`python -m book_memex.services.content_repair` prints its own report."""
    import sys

    from book_memex.services import content_repair

    (tmp_path / "library.db").touch()
    monkeypatch.setattr(content_repair, "run_repair_command", lambda *a, **kw: HOSTILE_REPORT)

    class Tty(io.StringIO):
        def isatty(self):
            return True

    outputs = []
    for stream in (io.StringIO(), Tty()):
        monkeypatch.setattr(sys, "stdout", stream)
        assert content_repair.main([str(tmp_path), "--status"]) == 0
        outputs.append(stream.getvalue())
    piped, tty = outputs
    _assert_ascii_and_unchanged(piped, tty)
    assert json.loads(piped) == HOSTILE_REPORT


def test_key_value_reports_pass_through_emit(hostile_lib, monkeypatch):
    path, _ = hostile_lib
    piped, tty = _piped_and_on_a_terminal(
        monkeypatch, ["reindex-metadata", "--all", "--library-path", str(path)])
    assert piped == tty == "books_reindexed=2\n"


# Calls that write to stdout, by qualified name (an import alias resolved:
# ``from typer import echo`` makes ``echo(...)`` a ``typer.echo``).
_STDOUT_CALLS = {
    "print", "builtins.print", "rich.print", "pprint.pprint", "pprint.pp",
    "typer.echo", "typer.secho", "click.echo", "click.secho",
}
# Names that are stdout itself.
_STDOUT_NAMES = {"sys.stdout", "sys.__stdout__"}

# Every stdout write in the package, pinned by its source text, with why it
# is inert. A second write in the same function, or a changed one, fails.
_EXPECTED_STDOUT = {
    # The funnel: cleaned on a terminal, byte-exact when piped (D15b).
    ("cli.py", "_emit", "out = sys.stdout"),
    # One-line notices; the path goes through clean() (D15).
    ("config.py", "save_config", "print(f'Configuration saved to {clean(config_path)}')"),
    ("config.py", "ensure_config_exists",
     "print(f'Created default configuration at {clean(config_path)}')"),
    # json.dumps with ensure_ascii: test_content_repair_module_report_is_ascii.
    ("services/content_repair.py", "main", "print(json.dumps(out, indent=2))"),
}


def _import_aliases(tree) -> dict:
    """Local name -> qualified name for every import in ``tree``."""
    import ast

    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    aliases[a.asname] = a.name
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for a in node.names:
                aliases[a.asname or a.name] = f"{node.module}.{a.name}"
    return aliases


def _qualified(node, aliases):
    """Dotted name of a Name/Attribute chain, its base resolved through the
    module's imports; None for anything else."""
    import ast

    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        base = _qualified(node.value, aliases)
        return base and f"{base}.{node.attr}"
    return None


def _stdout_writes(source: str):
    """``(function, line, source text)`` for each stdout write in ``source``:
    a print or echo not sent to stderr, ``os.write`` to fd 1, and every use
    of ``sys.stdout`` (shown with the node that uses it)."""
    import ast

    tree = ast.parse(source)
    aliases = _import_aliases(tree)
    found = []

    def visit(node, func):
        for child in ast.iter_child_nodes(node):
            name = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else func
            if isinstance(child, ast.Call):
                called = _qualified(child.func, aliases)
                kw = {k.arg: k.value for k in child.keywords}
                to_stderr = (
                    _qualified(kw["file"], aliases) == "sys.stderr" if "file" in kw
                    else isinstance(kw.get("err"), ast.Constant) and kw["err"].value is True)
                fd = child.args[0] if child.args else None
                if (called in _STDOUT_CALLS and not to_stderr) or (
                        called == "os.write" and isinstance(fd, ast.Constant) and fd.value == 1):
                    found.append((func, child.lineno, ast.unparse(child)))
            elif isinstance(child, (ast.Attribute, ast.Name)) and _qualified(child, aliases) in _STDOUT_NAMES:
                found.append((func, child.lineno, ast.unparse(node)))
            visit(child, name)

    visit(tree, "<module>")
    return found


def test_every_stdout_write_goes_through_emit():
    """D15b: a machine format reaches stdout only through cli._emit, which
    cleans it on a terminal; the few other writes are pinned by their text
    with why they are inert. A new or changed stdout write fails here."""
    from collections import Counter
    from pathlib import Path

    import book_memex

    root = Path(book_memex.__file__).parent
    found, where = Counter(), {}
    for module in sorted(root.rglob("*.py")):
        rel = module.relative_to(root).as_posix()
        for func, line, text in _stdout_writes(module.read_text(encoding="utf-8")):
            found[(rel, func, text)] += 1
            where.setdefault((rel, func, text), f"{rel}:{line}")
    expected = Counter(_EXPECTED_STDOUT)
    unlisted = {where[k]: k for k in found - expected}
    stale = sorted(expected - found)
    assert not unlisted, f"stdout writes outside cli._emit: {unlisted}"
    assert not stale, f"_EXPECTED_STDOUT names writes that are gone: {stale}"


def test_stdout_guard_sees_every_form():
    """The scan behind test_every_stdout_write_goes_through_emit."""
    assert _stdout_writes("def f():\n    print(1)\n    typer.echo(2, err=True)\n") == [
        ("f", 2, "print(1)")]
    assert _stdout_writes("def g():\n    out = sys.stdout\n") == [
        ("g", 2, "out = sys.stdout")]
    # A second write in a function that has a pinned one is its own entry.
    src = "def save_config():\n    print('saved')\n    print(f'repaired {path}')\n"
    assert [t for _, _, t in _stdout_writes(src)] == ["print('saved')", "print(f'repaired {path}')"]
    # Calls made through an import alias, and the other ways to reach fd 1.
    forms = (
        "from typer import echo\ndef f():\n    echo(x)\n",
        "from click import secho as say\ndef f():\n    say(x)\n",
        "from rich import print\ndef f():\n    print(x)\n",
        "import rich\ndef f():\n    rich.print(x)\n",
        "from pprint import pprint\ndef f():\n    pprint(x)\n",
        "import os\ndef f():\n    os.write(1, b'x')\n",
        "from sys import stdout\ndef f():\n    stdout.write(x)\n",
        "import sys as s\ndef f():\n    s.stdout.buffer.write(x)\n",
        "import sys\ndef f():\n    print(x, file=sys.stdout)\n",
        "import typer\ndef f():\n    typer.echo(x, err=False)\n",
    )
    for src in forms:
        assert [f for f, _, _ in _stdout_writes(src)][:1] == ["f"], src
    # Writes to stderr are not stdout writes.
    for src in (
        "import sys\ndef f():\n    print(x, file=sys.stderr)\n",
        "from sys import stderr\ndef f():\n    print(x, file=stderr)\n",
        "from typer import echo\ndef f():\n    echo(x, err=True)\n",
        "import os\ndef f():\n    os.write(2, b'x')\n",
    ):
        assert _stdout_writes(src) == [], src


def test_every_rich_console_is_hardened():
    """console.print / console.out reach the terminal raw on a console that
    is not harden()-ed; every Console the package builds is."""
    import ast
    from pathlib import Path

    import book_memex

    def unhardened(source):
        tree = ast.parse(source)
        aliases = _import_aliases(tree)
        hardened = {
            id(call.args[0]) for call in ast.walk(tree)
            if isinstance(call, ast.Call) and call.args
            and (_qualified(call.func, aliases) or "").split(".")[-1] == "harden"
        }
        return [
            node.lineno for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and _qualified(node.func, aliases) in {"rich.console.Console", "rich.get_console"}
            and id(node) not in hardened
        ]

    root = Path(book_memex.__file__).parent
    stray = [
        f"{module.relative_to(root).as_posix()}:{line}"
        for module in sorted(root.rglob("*.py"))
        for line in unhardened(module.read_text(encoding="utf-8"))
    ]
    assert not stray, stray
    assert unhardened("from rich.console import Console\nc = Console()\n") == [2]
    assert unhardened("from rich.console import Console\nc = harden(Console())\n") == []
