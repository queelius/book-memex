"""One open policy for CLI, REST and MCP, and messages that never paste a
user's value into a suggested command (closure 2026-12-18, decisions D12 and
D13).

D12: ``mcp`` never creates its store. A missing library (or a missing
parent directory) is one stderr line naming the path and the command that
creates it, exit 1, before any JSON-RPC. ``Library.open(create=False,
migrate=False)`` is the policy, and ``mcp.server.run_server`` uses it too.

D13: error, refusal and help text name commands with literal placeholders
(``<path>``, ``<uri>``, ``<id>``); a local path that must appear is
shell-quoted. Tested with hostile values holding ' ; $() and a newline.
Synthetic data only.
"""
from __future__ import annotations

import re
import shlex
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from book_memex import open_guard
from book_memex.cli import app
from book_memex.db.models import Book
from book_memex.library_db import Library

runner = CliRunner()

HOSTILE = "x'; touch pwned; $(touch pwned2)\nrm -rf ~ #"


def _commands(text: str) -> list:
    """The backtick-quoted commands a message suggests."""
    return re.findall(r"`([^`]*)`", text)


def _assert_no_value_in_commands(text: str, value: str) -> None:
    for command in _commands(text):
        for part in ("'", ";", "$(", "\n", "pwned", value):
            assert part not in command, (command, part)


def _new_library(path: Path) -> Path:
    Library.open(path).close()
    return path


def _drop_migration_record(lib_path: Path, name: str = "add_uri_columns") -> None:
    conn = sqlite3.connect(lib_path / "library.db")
    conn.execute("DELETE FROM schema_versions WHERE migration_name = ?", (name,))
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Library.open(create=..., migrate=...)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("rel", ["missing", "no/such/parent/lib"])
def test_open_without_create_refuses_and_creates_nothing(tmp_path, rel):
    target = tmp_path / rel
    with pytest.raises(open_guard.NotALibraryError, match="no such directory") as exc:
        Library.open(target, create=False)
    assert "Create one with `book-memex lib init <path>`" in str(exc.value)
    assert list(tmp_path.iterdir()) == []


def test_open_without_create_refuses_a_plain_directory(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(open_guard.NotALibraryError, match="no library.db"):
        Library.open(plain, create=False)
    assert list(plain.iterdir()) == []


def test_open_without_migrate_refuses_a_pending_migration(tmp_path):
    lib = _new_library(tmp_path / "lib")
    _drop_migration_record(lib)
    with pytest.raises(open_guard.MigrationPendingError, match="lib migrate"):
        Library.open(lib, create=False, migrate=False)
    # nothing was applied or snapshotted
    assert open_guard.pending_migrations(lib) == ["add_uri_columns"]
    assert not (lib / "backups").exists()


def test_open_defaults_still_create_for_the_python_api(tmp_path):
    lib = Library.open(tmp_path / "new")
    lib.close()
    assert (tmp_path / "new" / "library.db").is_file()


def test_open_existing_passes_its_policy_through(tmp_path):
    with pytest.raises(open_guard.NotALibraryError):
        open_guard.open_existing(tmp_path / "nope")
    assert not (tmp_path / "nope").exists()
    lib = open_guard.open_existing(tmp_path / "made", create=True)
    lib.close()
    assert (tmp_path / "made" / "library.db").is_file()


# ---------------------------------------------------------------------------
# mcp never creates its store (D12)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("rel", ["missing", "no/such/parent/lib"])
def test_run_server_never_creates_a_library(tmp_path, rel):
    from book_memex.mcp.server import run_server

    with pytest.raises(open_guard.NotALibraryError):
        run_server(tmp_path / rel)
    assert list(tmp_path.iterdir()) == []


def test_run_server_never_migrates(tmp_path):
    from book_memex.mcp.server import run_server

    lib = _new_library(tmp_path / "lib")
    _drop_migration_record(lib)
    with pytest.raises(open_guard.MigrationPendingError):
        run_server(lib)
    assert open_guard.pending_migrations(lib) == ["add_uri_columns"]


@pytest.mark.parametrize("command", ["mcp", "mcp-serve"])
@pytest.mark.parametrize("make", ["missing", "parent", "plain"])
def test_mcp_missing_store_is_one_stderr_line(tmp_path, monkeypatch, command, make):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    root = tmp_path / "root"
    root.mkdir()
    if make == "missing":
        target = root / "lib"
    elif make == "parent":
        target = root / "no" / "such" / "lib"
    else:
        target = root / "lib"
        target.mkdir()
    before = sorted(p.relative_to(root) for p in root.rglob("*"))

    r = runner.invoke(app, [command, str(target)])

    assert r.exit_code == 1
    assert r.stdout == ""  # stdout is the JSON-RPC channel
    lines = [line for line in r.stderr.splitlines() if line.strip()]
    assert len(lines) == 1, r.stderr
    assert str(target) in lines[0]
    assert "`book-memex lib init <path>`" in lines[0]
    assert sorted(p.relative_to(root) for p in root.rglob("*")) == before


@pytest.mark.parametrize("command", ["mcp", "mcp-serve"])
@pytest.mark.parametrize("make", ["foreign", "garbage"])
def test_mcp_refuses_a_library_db_that_is_not_a_library(tmp_path, monkeypatch, command, make):
    """A library.db without a books table (somebody else's SQLite file) or
    one that is not SQLite at all: one stderr line, exit 1, no JSON-RPC, and
    the file is left byte for byte (closure review, D12 triage)."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    target = tmp_path / "lib"
    target.mkdir()
    db = target / "library.db"
    if make == "foreign":
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
        conn.commit()
        conn.close()
    else:
        db.write_bytes(b"not a database\n" * 64)
    before = db.read_bytes()

    r = runner.invoke(app, [command, str(target)])

    assert r.exit_code == 1
    assert r.stdout == ""
    lines = [line for line in r.stderr.splitlines() if line.strip()]
    assert len(lines) == 1, r.stderr
    assert "not a book-memex library" in lines[0] and str(db) in lines[0]
    assert db.read_bytes() == before
    assert sorted(p.name for p in target.iterdir()) == ["library.db"]


def test_mcp_without_path_or_default_is_one_line(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    r = runner.invoke(app, ["mcp"])
    assert r.exit_code == 1
    assert r.stdout == ""
    lines = [line for line in r.stderr.splitlines() if line.strip()]
    assert len(lines) == 1, r.stderr
    assert "`book-memex config --library-path <path>`" in lines[0]


def test_mcp_with_a_configured_default_that_is_gone(tmp_path, monkeypatch):
    import json

    cfg = tmp_path / "cfg" / "book-memex"
    cfg.mkdir(parents=True)
    gone = tmp_path / "gone" / "lib"
    (cfg / "config.json").write_text(json.dumps({"library": {"default_path": str(gone)}}))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    r = runner.invoke(app, ["mcp"])
    assert r.exit_code == 1
    assert r.stdout == ""
    assert str(gone) in r.stderr and "`book-memex lib init <path>`" in r.stderr
    assert not gone.parent.exists()


def test_mcp_hostile_path_stays_on_one_line_and_out_of_the_command(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    hostile = tmp_path / HOSTILE
    r = runner.invoke(app, ["mcp", str(hostile)])
    assert r.exit_code == 1
    assert r.stdout == ""
    lines = [line for line in r.stderr.splitlines() if line.strip()]
    assert len(lines) == 1, r.stderr
    _assert_no_value_in_commands(r.stderr, HOSTILE)
    assert not list(tmp_path.glob("x*"))


HOSTILE_ONE_LINE = HOSTILE.replace("\n", " ")


def test_hostile_library_path_in_the_migrate_hint_is_shell_quoted(tmp_path, monkeypatch):
    """The one place a path must appear in a command: shlex-quoted, so it
    pastes back as exactly that path."""
    import book_memex.mcp.server as mcp_server

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setattr(mcp_server, "run_server", lambda path: None)
    lib = _new_library(tmp_path / HOSTILE_ONE_LINE)
    _drop_migration_record(lib)

    with pytest.raises(open_guard.MigrationPendingError) as exc:
        open_guard.refuse_if_pending(lib)
    (command,) = _commands(str(exc.value))
    assert shlex.split(command) == ["book-memex", "lib", "migrate", str(lib)]

    r = runner.invoke(app, ["mcp", str(lib)])
    assert r.exit_code == 1 and r.stdout == ""
    assert "book-memex lib migrate " + shlex.quote(str(lib)) in r.stderr
    assert len([line for line in r.stderr.splitlines() if line.strip()]) == 1, r.stderr
    assert not list(tmp_path.glob("pwned*"))


def test_control_character_path_in_the_migrate_hint_uses_a_placeholder(tmp_path, monkeypatch):
    """shlex.quote keeps a newline inside the quotes, which split the hint
    over two stderr lines (closure review F3). Such a path is shown once with
    repr and the command takes the `<library>` placeholder."""
    import book_memex.mcp.server as mcp_server

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setattr(mcp_server, "run_server", lambda path: None)
    lib = _new_library(tmp_path / HOSTILE)
    _drop_migration_record(lib)

    with pytest.raises(open_guard.MigrationPendingError) as exc:
        open_guard.refuse_if_pending(lib)
    assert _commands(str(exc.value)) == [open_guard.MIGRATE_COMMAND]
    assert "\n" not in str(exc.value)

    for command in ("mcp", "mcp-serve"):
        r = runner.invoke(app, [command, str(lib)])
        assert r.exit_code == 1 and r.stdout == ""
        lines = [line for line in r.stderr.splitlines() if line.strip()]
        assert len(lines) == 1, r.stderr
        assert repr(str(lib)) in lines[0]
        assert "`book-memex lib migrate <library>`" in lines[0]
        _assert_no_value_in_commands(r.stderr, HOSTILE)
    assert open_guard.pending_migrations(lib) == ["add_uri_columns"]
    assert not list(tmp_path.glob("pwned*"))


def test_snapshot_notice_keeps_a_control_character_path_on_one_line(tmp_path):
    snap = tmp_path / "a\nb" / "backups" / "library.pre-migrate.db"
    notice = open_guard.describe_snapshot(snap, ["add_uri_columns"])
    assert "\n" not in notice and repr(str(snap)) in notice


# ---------------------------------------------------------------------------
# Placeholders in CLI hints (D13)
# ---------------------------------------------------------------------------

def test_import_calibre_into_a_missing_library_names_the_real_command(tmp_path):
    calibre = tmp_path / "calibre"
    calibre.mkdir()
    target = tmp_path / HOSTILE
    r = runner.invoke(app, ["import", "calibre", str(calibre), str(target)])
    assert r.exit_code == 1
    assert "`book-memex lib init <path>`" in r.output
    assert "book-memex init" not in r.output
    _assert_no_value_in_commands(r.output, HOSTILE)
    assert not target.exists()


def test_book_delete_undo_hint_uses_a_placeholder(tmp_path):
    lib = Library.open(tmp_path / "lib")
    book = Book(unique_id="u1", title="T")
    lib.session.add(book)
    lib.session.commit()
    book_id = book.id
    lib.close()
    r = runner.invoke(app, ["book", "delete", str(book_id), str(tmp_path / "lib"), "-y"])
    assert r.exit_code == 0, r.output
    assert "`book-memex book restore <id>`" in r.output
    assert f"book restore {book_id}" not in r.output


def test_mcp_hard_delete_refusal_names_no_record(tmp_path):
    from book_memex.mcp.tools import HARD_DELETE_COMMAND, archive_record_impl

    lib = Library.open(tmp_path / "lib")
    try:
        book = Book(unique_id="u1", title="T")
        lib.session.add(book)
        lib.session.commit()
        for uri in (book.uri, book.uri + "#" + HOSTILE.replace("\n", "%0A")):
            with pytest.raises(PermissionError) as exc:
                archive_record_impl(lib.session, uri=uri, hard=True, allow_hard=False)
            message = str(exc.value)
            assert book.unique_id not in message
            assert _commands(message)[0] == HARD_DELETE_COMMAND == "book-memex archive --hard <uri>"
            _assert_no_value_in_commands(message, HOSTILE)
        assert lib.session.get(Book, book.id) is not None
    finally:
        lib.close()


def test_hint_commands_in_the_cli_use_placeholders():
    """A static sweep: no f-string in cli.py suggests a `book-memex ...`
    command with an interpolated value in the command itself."""
    source = (Path(__file__).resolve().parents[1] / "book_memex" / "cli.py").read_text()
    offenders = [
        line.strip() for line in source.splitlines()
        if re.search(r"""f["'].*book-memex [a-z-]+[^`"']*\{(?!CREATE_COMMAND)""", line)
    ]
    assert offenders == []


def test_export_echo_hint_names_no_path(tmp_path):
    """`export echo` suggested `longecho check <its output path>` with the
    path pasted in (closure D13); the path is shown on its own line."""
    lib_path = _new_library(tmp_path / "lib")
    out = tmp_path / HOSTILE_ONE_LINE.replace("/", "_").replace("~", "home")
    r = runner.invoke(app, ["export", "echo", str(lib_path), str(out)])
    assert r.exit_code == 0, r.output
    assert "Verify with `longecho check <output dir>`" in r.output
    assert all("pwned" not in line for line in r.output.splitlines() if "longecho" in line)
    _assert_no_value_in_commands(r.output, str(out))
