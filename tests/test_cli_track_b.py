"""CLI regressions from audit track book-B (B7, B8/M2, B9, B12, B15, B16, B18, B21, B23, B26).

All fixtures are synthetic.
"""

import ast
import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from book_memex.cli import app
from book_memex.library_db import Library

runner = CliRunner()
REPO = Path(__file__).resolve().parents[1]


def _make_library(path: Path, books):
    """books: list of (title, author, status, rating)."""
    lib = Library.open(path)
    ids = []
    try:
        for i, (title, author, status, rating) in enumerate(books):
            src = path.parent / f"src-{path.name}-{i}.txt"
            src.write_text(f"synthetic content {i}")
            book = lib.add_book(src, {"title": title, "creators": [author], "language": "en"},
                                extract_text=False, extract_cover=False)
            if status is not None:
                lib.update_reading_status(book.id, status, rating=rating)
            ids.append(book.id)
    finally:
        lib.close()
    return ids


def _rows(lib_path, sql):
    conn = sqlite3.connect(lib_path / "library.db")
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


@pytest.fixture
def lib4(tmp_path):
    path = tmp_path / "lib"
    ids = _make_library(path, [
        ("Unread Low", "A", "unread", 1),
        ("Unread High", "B", "unread", 5),
        ("Read Low", "C", "read", 2),
        ("Plain", "D", None, None),
    ])
    return path, ids


# --- book purge (B8, M2) -------------------------------------------------


def test_purge_requires_a_criterion(lib4):
    path, _ = lib4
    r = runner.invoke(app, ["book", "purge", str(path), "--execute"], input="y\n")
    assert r.exit_code == 1
    assert "at least one criterion" in r.output
    assert _rows(path, "SELECT COUNT(*) FROM books WHERE archived_at IS NULL") == [(4,)]


def test_purge_unread_dry_run_does_not_crash(lib4):
    path, _ = lib4
    r = runner.invoke(app, ["book", "purge", str(path), "--unread"])
    assert r.exit_code == 0, r.output
    assert "DRY RUN" in r.output
    assert "Unread Low" in r.output and "Unread High" in r.output
    assert "Read Low" not in r.output
    assert _rows(path, "SELECT COUNT(*) FROM books WHERE archived_at IS NULL") == [(4,)]


def test_purge_unread_and_rating_archives_by_default(lib4):
    path, ids = lib4
    r = runner.invoke(app, ["book", "purge", str(path), "--unread", "--max-rating", "2",
                            "--execute"], input="y\n")
    assert r.exit_code == 0, r.output
    archived = _rows(path, "SELECT title FROM books WHERE archived_at IS NOT NULL")
    assert archived == [("Unread Low",)]
    # Soft delete keeps the row and its reading metadata.
    assert _rows(path, "SELECT COUNT(*) FROM books") == [(4,)]


def test_purge_hard_cleans_fts_and_needs_hard_for_files(lib4):
    path, ids = lib4
    r = runner.invoke(app, ["book", "purge", str(path), "--author", "C", "--execute",
                            "--delete-files"], input="y\n")
    assert r.exit_code == 1
    assert "--delete-files requires --hard" in r.output

    r = runner.invoke(app, ["book", "purge", str(path), "--author", "C", "--execute",
                            "--hard", "--delete-files"], input="y\n")
    assert r.exit_code == 0, r.output
    assert _rows(path, "SELECT COUNT(*) FROM books WHERE title = 'Read Low'") == [(0,)]
    assert _rows(path, "SELECT COUNT(*) FROM books_fts WHERE title = 'Read Low'") == [(0,)]
    assert _rows(path, "SELECT COUNT(*) FROM books") == [(3,)]


# --- book open (B7) ------------------------------------------------------


def test_book_open_uses_the_stored_path(lib4, monkeypatch):
    path, ids = lib4
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: calls.append(args))
    monkeypatch.setattr("platform.system", lambda: "Linux")
    r = runner.invoke(app, ["book", "open", str(ids[0]), str(path)])
    assert r.exit_code == 0, r.output
    (args,) = calls
    opened = Path(args[-1])
    assert opened.exists()
    assert "files/files" not in str(opened)


# --- query sql (B12) -----------------------------------------------------


def test_query_sql_accepts_timestamp_columns(lib4):
    path, _ = lib4
    r = runner.invoke(app, ["query", "sql", "SELECT id, created_at FROM books ORDER BY id",
                            str(path), "--format", "json"])
    assert r.exit_code == 0, r.output
    data = json.loads(r.output[: r.output.rindex("]") + 1])
    assert len(data) == 4 and "created_at" in data[0]


def test_query_sql_limit_and_read_only(lib4):
    path, _ = lib4
    r = runner.invoke(app, ["query", "sql", "SELECT id FROM books", str(path), "--limit", "1",
                            "--format", "csv"])
    assert r.exit_code == 0, r.output
    assert "1 row(s) returned" in r.stdout
    # The cut-off is announced on stderr, so `--format csv > file` is never
    # truncated silently.
    assert "output stopped at 1 row(s)" in r.stderr
    assert "output stopped" not in r.stdout

    r = runner.invoke(app, ["query", "sql", "SELECT id FROM books", str(path), "--format", "csv"])
    assert r.exit_code == 0, r.output
    assert "output stopped" not in r.output

    for stmt in ("DELETE FROM books", "SELECT 1; DELETE FROM books",
                 "UPDATE books SET title = 'x'"):
        r = runner.invoke(app, ["query", "sql", stmt, str(path)])
        assert r.exit_code == 1
    assert _rows(path, "SELECT COUNT(*) FROM books") == [(4,)]


def test_query_sql_can_query_fts_tables(lib4):
    """The docstring's own books_fts MATCH example must run (review R1):
    FTS5's constructor reads PRAGMA data_version, which the read-only
    authorizer has to admit."""
    path, _ = lib4
    r = runner.invoke(app, ["query", "sql",
                            "SELECT title FROM books_fts WHERE books_fts MATCH 'unread'",
                            str(path), "--format", "json"])
    assert r.exit_code == 0, r.output
    data = json.loads(r.output[: r.output.rindex("]") + 1])
    assert sorted(row["title"] for row in data) == ["Unread High", "Unread Low"]


# --- lib check --verify-hashes (B15) -------------------------------------


def test_lib_check_verify_hashes_detects_changed_file(lib4):
    path, _ = lib4
    r = runner.invoke(app, ["lib", "check", str(path), "--verify-hashes"])
    assert r.exit_code == 0, r.output
    assert "Hash mismatch" not in r.output

    (rel,) = _rows(path, "SELECT path FROM files ORDER BY id LIMIT 1")[0:1]
    (path / rel[0]).write_text("bit rot")
    r = runner.invoke(app, ["lib", "check", str(path), "--verify-hashes"])
    assert r.exit_code == 1
    assert "Hash mismatch" in r.output
    assert "Hash mismatches: 1" in r.output


# --- restore / --archived / delete --hard (B16) ---------------------------


def test_restore_list_archived_and_hard_delete_archived(lib4):
    path, ids = lib4
    assert runner.invoke(app, ["book", "delete", str(ids[3]), str(path), "-y"]).exit_code == 0

    r = runner.invoke(app, ["query", "list", str(path), "--archived"])
    assert r.exit_code == 0, r.output
    assert "Plain" in r.output and "Unread Low" not in r.output

    r = runner.invoke(app, ["book", "restore", str(ids[3]), str(path)])
    assert r.exit_code == 0, r.output
    assert _rows(path, f"SELECT archived_at FROM books WHERE id = {ids[3]}") == [(None,)]

    # Archive again, then purge it for good: --hard must find archived rows.
    runner.invoke(app, ["book", "delete", str(ids[3]), str(path), "-y"])
    r = runner.invoke(app, ["book", "delete", str(ids[3]), str(path)])
    assert r.exit_code == 1 and "need --hard" in r.output
    r = runner.invoke(app, ["book", "delete", str(ids[3]), str(path), "--hard", "-y"])
    assert r.exit_code == 0, r.output
    assert _rows(path, f"SELECT COUNT(*) FROM books WHERE id = {ids[3]}") == [(0,)]


def test_rest_restore_endpoint(lib4):
    from fastapi.testclient import TestClient
    from book_memex import server

    path, ids = lib4
    lib = Library.open(path)
    try:
        server.set_library(lib)
        client = TestClient(server.app)
        assert client.delete(f"/api/books/{ids[0]}").status_code == 200
        assert client.get(f"/api/books/{ids[0]}").status_code == 404
        r = client.post(f"/api/books/{ids[0]}/restore")
        assert r.status_code == 200
        assert client.get(f"/api/books/{ids[0]}").status_code == 200
        assert client.post("/api/books/99999/restore").status_code == 404
    finally:
        lib.close()


# --- note add (B18) -------------------------------------------------------


def test_note_add_rejects_unknown_and_archived_books(lib4):
    path, ids = lib4
    before = _rows(path, "SELECT COUNT(*) FROM marginalia")
    r = runner.invoke(app, ["note", "add", "999", str(path), "-c", "stray"])
    assert r.exit_code == 1 and "not found" in r.output
    runner.invoke(app, ["book", "delete", str(ids[0]), str(path), "-y"])
    r = runner.invoke(app, ["note", "add", str(ids[0]), str(path), "-c", "stray"])
    assert r.exit_code == 1 and "archived" in r.output
    assert _rows(path, "SELECT COUNT(*) FROM marginalia") == before

    r = runner.invoke(app, ["note", "add", str(ids[1]), str(path), "-c", "kept"])
    assert r.exit_code == 0, r.output
    r = runner.invoke(app, ["note", "add", "0", str(path), "-c", "collection"])
    assert r.exit_code == 0, r.output
    assert _rows(path, "SELECT COUNT(*) FROM marginalia")[0][0] == before[0][0] + 2


# --- typer.Exit is never swallowed (B9) -----------------------------------


def _swallow_sites(path: Path, exc: str):
    tree = ast.parse(path.read_text())

    def name_of(node):
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            base = name_of(node.value)
            return f"{base}.{node.attr}" if base else node.attr
        return None

    def handler_names(h):
        if h.type is None:
            return {"<bare>"}
        types = h.type.elts if isinstance(h.type, ast.Tuple) else [h.type]
        return {name_of(t) for t in types}

    class Finder(ast.NodeVisitor):
        found = False

        def visit_FunctionDef(self, node):
            pass

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Raise(self, node):
            target = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
            if target is not None and name_of(target) == exc:
                self.found = True

    sites = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        finder = Finder()
        for stmt in node.body + node.orelse:
            finder.visit(stmt)
        if not finder.found:
            continue
        for h in node.handlers:
            names = handler_names(h)
            if exc in names:
                break
            if names & {"Exception", "BaseException", "<bare>"}:
                sites.append(h.lineno)
                break
    return sites


def test_no_generic_handler_swallows_typer_exit():
    assert _swallow_sites(REPO / "book_memex" / "cli.py", "typer.Exit") == []


def test_no_generic_handler_swallows_http_exception():
    assert _swallow_sites(REPO / "book_memex" / "server.py", "HTTPException") == []


def test_exit_code_zero_survives(tmp_path):
    """`import calibre` on an empty folder used to print an error and exit 1."""
    lib = tmp_path / "lib"
    Library.open(lib).close()
    empty = tmp_path / "calibre"
    empty.mkdir()
    r = runner.invoke(app, ["import", "calibre", str(empty), str(lib)])
    assert "Error importing Calibre library" not in r.output
    assert r.exit_code == 0, r.output


# --- expanduser (B26) ----------------------------------------------------


def test_library_path_expands_tilde(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    _make_library(tmp_path / "books", [("Tilde", "T", None, None)])
    monkeypatch.chdir(tmp_path)
    r = runner.invoke(app, ["query", "list", "~/books"])
    assert r.exit_code == 0, r.output
    assert "Tilde" in r.output
    assert not (tmp_path / "~").exists()


def test_library_open_expands_tilde(tmp_path, monkeypatch):
    """The Python API, not only the CLI, expands "~" (B26)."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    lib = Library.open("~/books")
    try:
        assert lib.library_path == tmp_path / "home" / "books"
        assert (tmp_path / "home" / "books" / "library.db").exists()
    finally:
        lib.close()
    assert not (tmp_path / "~").exists()


# --- config (B21) --------------------------------------------------------


def test_config_honours_xdg_and_legacy(tmp_path, monkeypatch):
    from book_memex import config

    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    assert config.get_config_path() == xdg / "book-memex" / "config.json"

    legacy = xdg / "ebk" / "config.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("{}")
    assert config.get_config_path() == legacy  # pre-rename config keeps working

    current = xdg / "book-memex" / "config.json"
    current.parent.mkdir(parents=True)
    current.write_text("{}")
    assert config.get_config_path() == current

    monkeypatch.setenv("XDG_CONFIG_HOME", "relative/dir")  # ignored per spec
    assert config.get_config_path().is_relative_to(home)


def test_config_finds_old_dot_config_ebk_when_xdg_points_elsewhere(tmp_path, monkeypatch):
    """Review R6: the pre-rename code always read ~/.config/ebk, ignoring
    XDG_CONFIG_HOME, so a user with XDG_CONFIG_HOME set elsewhere must not
    silently lose that config."""
    from book_memex import config

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    old = home / ".config" / "ebk" / "config.json"
    old.parent.mkdir(parents=True)
    old.write_text('{"library": {"default_path": "/synthetic/books"}}')
    assert config.get_config_path() == old
    assert config.load_config().library.default_path == "/synthetic/books"

    # An XDG-located ebk config still wins over it, and the new file over both.
    xdg_legacy = tmp_path / "xdg" / "ebk" / "config.json"
    xdg_legacy.parent.mkdir(parents=True)
    xdg_legacy.write_text("{}")
    assert config.get_config_path() == xdg_legacy
    current = tmp_path / "xdg" / "book-memex" / "config.json"
    current.parent.mkdir(parents=True)
    current.write_text("{}")
    assert config.get_config_path() == current


def test_config_warnings_go_to_stderr(tmp_path, monkeypatch, capsys):
    from book_memex import config

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    bad = tmp_path / "book-memex" / "config.json"
    bad.parent.mkdir(parents=True)
    bad.write_text('{"server": {"no_such_key": 1}}')
    cfg = config.load_config()
    out = capsys.readouterr()
    assert out.out == ""
    assert "Failed to load config" in out.err
    assert isinstance(cfg, config.EBKConfig)


# --- reader progress flush (B23) -----------------------------------------


def test_reader_flushes_pending_progress_on_hide():
    js = (REPO / "book_memex" / "server" / "static" / "reader.js").read_text()
    assert 'addEventListener("pagehide", flushProgress)' in js
    assert 'document.visibilityState === "hidden"' in js
    assert "keepalive: true" in js
    if shutil.which("node"):
        out = subprocess.run(["node", "--check", str(REPO / "book_memex" / "server" / "static" / "reader.js")],
                             capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr
