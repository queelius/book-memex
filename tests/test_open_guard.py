"""Opening a library never creates one by accident (audit book-B-B13).

Commands other than ``lib init`` and the imports refuse a path without
``library.db``; a pending schema migration gets a backup-API snapshot in
``<library>/backups/`` before the open applies it. Synthetic data only.
"""

import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from book_memex import open_guard
from book_memex.cli import app
from book_memex.library_db import Library

runner = CliRunner()


def _new_library(path: Path) -> Path:
    Library.open(path).close()
    return path


def _drop_migration_record(lib_path: Path, name: str) -> None:
    """Make one recorded migration look pending (its function is idempotent)."""
    conn = sqlite3.connect(lib_path / "library.db")
    try:
        conn.execute("DELETE FROM schema_versions WHERE migration_name = ?", (name,))
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("args", [
    ["query", "stats"],
    ["query", "list"],
    ["export", "json", "{lib}", "{out}"],
    ["view", "list", "--library", "{lib}"],
])
def test_commands_refuse_a_directory_that_is_not_a_library(tmp_path, args):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "keep.txt").write_text("x")
    argv = [a.format(lib=plain, out=tmp_path / "o.json") for a in args]
    if "{lib}" not in " ".join(args):
        argv.append(str(plain))
    r = runner.invoke(app, argv)
    assert r.exit_code == 1, r.output
    assert "not a book-memex library" in r.output
    # Nothing was created in the directory.
    assert sorted(p.name for p in plain.iterdir()) == ["keep.txt"]


def test_lib_init_and_import_still_create(tmp_path):
    lib = tmp_path / "newlib"
    r = runner.invoke(app, ["lib", "init", str(lib)])
    assert r.exit_code == 0, r.output
    assert (lib / "library.db").exists()

    other = tmp_path / "other"
    other.mkdir()
    src = tmp_path / "book.txt"
    src.write_text("synthetic text for an import")
    r = runner.invoke(app, ["import", "add", str(src), str(other), "--title", "T",
                            "--no-auto-metadata", "--no-text", "--no-cover"])
    assert r.exit_code == 0, r.output
    assert (other / "library.db").exists()


def test_foreign_sqlite_file_is_refused(tmp_path):
    lib = tmp_path / "foreign"
    lib.mkdir()
    conn = sqlite3.connect(lib / "library.db")
    conn.execute("CREATE TABLE notes (x)")
    conn.commit()
    conn.close()
    r = runner.invoke(app, ["query", "stats", str(lib)])
    assert r.exit_code == 1
    assert "has no 'books' table" in r.output
    conn = sqlite3.connect(lib / "library.db")
    try:
        tables = {t for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert tables == {"notes"}


def test_pending_migration_takes_a_snapshot_first(tmp_path):
    lib = _new_library(tmp_path / "lib")
    assert open_guard.pending_migrations(lib) == []
    _drop_migration_record(lib, "add_uri_columns")
    assert open_guard.pending_migrations(lib) == ["add_uri_columns"]

    r = runner.invoke(app, ["query", "stats", str(lib)])
    assert r.exit_code == 0, r.output
    snaps = sorted((lib / "backups").glob("library.pre-migrate-*.db"))
    assert len(snaps) == 1
    assert "snapshot saved to" in r.stderr
    # The snapshot is the pre-migration state; the live DB is migrated.
    conn = sqlite3.connect(snaps[0])
    try:
        names = {n for (n,) in conn.execute("SELECT migration_name FROM schema_versions")}
    finally:
        conn.close()
    assert "add_uri_columns" not in names
    assert open_guard.pending_migrations(lib) == []

    # Up to date now: no second snapshot.
    r = runner.invoke(app, ["query", "stats", str(lib)])
    assert r.exit_code == 0
    assert len(list((lib / "backups").glob("*.db"))) == 1


def test_snapshot_refused_without_free_space(tmp_path, monkeypatch):
    lib = _new_library(tmp_path / "lib")
    _drop_migration_record(lib, "add_uri_columns")

    class _Usage:
        free = 1024

    monkeypatch.setattr(open_guard.shutil, "disk_usage", lambda p: _Usage())
    r = runner.invoke(app, ["query", "stats", str(lib)])
    assert r.exit_code == 1
    assert "snapshot of library.db needs" in r.stderr
    # Nothing migrated, nothing written.
    assert open_guard.pending_migrations(lib) == ["add_uri_columns"]
    assert list((lib / "backups").glob("*.db")) == []


def test_lib_migrate_snapshots_unless_no_backup(tmp_path):
    lib = _new_library(tmp_path / "lib")
    _drop_migration_record(lib, "add_uri_columns")
    r = runner.invoke(app, ["lib", "migrate", str(lib), "--no-backup"])
    assert r.exit_code == 0, r.output
    assert not (lib / "backups").exists()

    _drop_migration_record(lib, "add_uri_columns")
    r = runner.invoke(app, ["lib", "migrate", str(lib)])
    assert r.exit_code == 0, r.output
    assert len(list((lib / "backups").glob("library.pre-migrate-*.db"))) == 1


def test_mcp_and_alias_refuse_non_library_on_stderr(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    for name in ("mcp", "mcp-serve"):
        r = runner.invoke(app, [name, str(plain)])
        assert r.exit_code == 1
        assert r.stdout == ""  # stdout is the JSON-RPC channel
        assert "not a book-memex library" in r.stderr
    assert list(plain.iterdir()) == []


def test_mcp_alias_runs_the_same_server(tmp_path, monkeypatch):
    lib = _new_library(tmp_path / "lib")
    calls = []
    import book_memex.mcp.server as mcp_server

    monkeypatch.setattr(mcp_server, "run_server", lambda path: calls.append(Path(path)))
    for name in ("mcp", "mcp-serve"):
        r = runner.invoke(app, [name, str(lib)])
        assert r.exit_code == 0, r.output
    assert calls == [lib, lib]


def test_server_init_refuses_non_library(tmp_path):
    from book_memex import server

    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(open_guard.NotALibraryError):
        server.init_library(plain)
    assert list(plain.iterdir()) == []


def test_serve_refuses_non_library(tmp_path, monkeypatch):
    import uvicorn

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: calls.append(a))
    plain = tmp_path / "plain"
    plain.mkdir()
    r = runner.invoke(app, ["serve", str(plain), "--no-open"])
    assert r.exit_code == 1
    assert "not a book-memex library" in r.output
    assert calls == [] and list(plain.iterdir()) == []


def test_path_with_hash_and_question_mark(tmp_path):
    """The read-only probes use Path.as_uri(), so odd characters are safe."""
    lib = _new_library(tmp_path / "we#ird?lib %20")
    _drop_migration_record(lib, "add_uri_columns")
    assert open_guard.pending_migrations(lib) == ["add_uri_columns"]
    r = runner.invoke(app, ["query", "stats", str(lib)])
    assert r.exit_code == 0, r.output
    assert len(list((lib / "backups").glob("*.db"))) == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == ["we#ird?lib %20"]


# --- book-B review fixes (B-R1, B-R2, B-R5) --------------------------------

_HOT_JOURNAL_WRITER = r'''
import os, sqlite3, sys
c = sqlite3.connect(sys.argv[1], isolation_level=None)
c.execute("PRAGMA cache_size=1")
c.execute("BEGIN")
c.execute("CREATE TABLE crash_junk(x)")
c.execute("INSERT INTO crash_junk SELECT randomblob(2000) FROM (WITH RECURSIVE "
          "n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 3000) SELECT i FROM n)")
os._exit(0)
'''


def _leave_hot_journal(lib_path: Path) -> Path:
    """Kill a writer in the middle of a transaction that spilled to disk,
    as an OOM kill or a federation call timeout would."""
    import subprocess
    import sys

    subprocess.run([sys.executable, "-c", _HOT_JOURNAL_WRITER, str(lib_path / "library.db")],
                   check=True)
    journal = lib_path / "library.db-journal"
    assert journal.exists() and journal.stat().st_size > 0
    return journal


def _tables_of(lib_path: Path) -> set:
    conn = sqlite3.connect(lib_path / "library.db")
    try:
        return {t for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()


def test_hot_journal_is_rolled_back_not_refused(tmp_path, monkeypatch):
    """A read-only probe cannot roll back a hot journal (SQLITE_READONLY_ROLLBACK),
    so every command used to report 'not a book-memex library' after a crash."""
    lib = _new_library(tmp_path / "lib")
    journal = _leave_hot_journal(lib)
    assert open_guard.ensure_library(lib) == lib
    assert not journal.exists()
    assert "crash_junk" not in _tables_of(lib)  # the torn transaction is undone

    journal = _leave_hot_journal(lib)
    r = runner.invoke(app, ["query", "stats", str(lib)])
    assert r.exit_code == 0, r.output
    assert not journal.exists()

    import book_memex.mcp.server as mcp_server

    calls = []
    monkeypatch.setattr(mcp_server, "run_server", lambda path: calls.append(Path(path)))
    journal = _leave_hot_journal(lib)
    r = runner.invoke(app, ["mcp", str(lib)])
    assert r.exit_code == 0, r.output
    assert calls == [lib] and not journal.exists()
    assert "crash_junk" not in _tables_of(lib)


def test_mcp_refuses_pending_migration_without_writing(tmp_path, monkeypatch):
    lib = _new_library(tmp_path / "lib")
    _drop_migration_record(lib, "add_uri_columns")
    import book_memex.mcp.server as mcp_server

    calls = []
    monkeypatch.setattr(mcp_server, "run_server", lambda path: calls.append(path))
    for name in ("mcp", "mcp-serve"):
        r = runner.invoke(app, [name, str(lib)])
        assert r.exit_code == 1
        assert r.stdout == ""
        assert "lib migrate" in r.stderr and "add_uri_columns" in r.stderr
    assert calls == []
    assert not (lib / "backups").exists()
    assert open_guard.pending_migrations(lib) == ["add_uri_columns"]

    # After `lib migrate`, the server starts.
    r = runner.invoke(app, ["lib", "migrate", str(lib)])
    assert r.exit_code == 0, r.output
    r = runner.invoke(app, ["mcp", str(lib)])
    assert r.exit_code == 0, r.output
    assert calls == [lib]


def test_serve_and_server_init_refuse_pending_migration(tmp_path, monkeypatch):
    import uvicorn
    from book_memex import server

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: calls.append(a))
    lib = _new_library(tmp_path / "lib")
    _drop_migration_record(lib, "add_uri_columns")

    r = runner.invoke(app, ["serve", str(lib), "--no-open"])
    assert r.exit_code == 1
    assert "lib migrate" in r.stderr
    with pytest.raises(open_guard.MigrationPendingError, match="lib migrate"):
        server.init_library(lib)
    assert calls == []
    assert not (lib / "backups").exists()
    assert open_guard.pending_migrations(lib) == ["add_uri_columns"]


@pytest.mark.parametrize("command", [["mcp"], ["mcp-serve"], ["serve", "--no-open"]])
def test_pending_migration_command_can_be_copied_in_one_piece(tmp_path, monkeypatch, command):
    """The suggested `book-memex lib migrate <path>` stays on one line, as written.

    Rich wrapped the error at 80 columns (stderr is not a terminal), inside the
    command and the path, and read "[...]" in a path as markup. A long path
    with brackets and a space shows both; the path comes back shell-quoted.
    """
    import shlex

    import uvicorn

    import book_memex.mcp.server as mcp_server

    monkeypatch.delenv("COLUMNS", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setattr(mcp_server, "run_server", lambda path: None)
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    lib = _new_library(tmp_path / ("a long library folder [2026] " * 4).strip())
    _drop_migration_record(lib, "add_uri_columns")
    expected = f"book-memex lib migrate {shlex.quote(str(lib))}"
    assert len(expected) > 120

    r = runner.invoke(app, [command[0], str(lib), *command[1:]])

    assert r.exit_code == 1
    assert r.stdout == ""
    assert expected in r.stderr.replace("\r", "")
    assert f"schema migration pending in {lib} (add_uri_columns)" in r.stderr


def test_mcp_missing_path_reports_on_stderr_only(tmp_path, monkeypatch):
    missing = tmp_path / "nope"
    r = runner.invoke(app, ["mcp", str(missing)])
    assert r.exit_code == 1
    assert r.stdout == ""
    assert "Library not found" in r.stderr

    # No path and no configured default: the hint goes to stderr as well.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    r = runner.invoke(app, ["mcp"])
    assert r.exit_code == 1
    assert r.stdout == ""
    assert "No library path specified" in r.stderr


class _FailingSource:
    """A source connection whose backup writes part of the copy, then is
    interrupted (Ctrl-C, or an exception from the backup API)."""

    def __init__(self, conn):
        self._conn = conn

    def backup(self, target, **_kw):
        target.execute("CREATE TABLE half_copied(x)")
        target.execute("INSERT INTO half_copied VALUES (randomblob(4096))")
        target.commit()
        raise KeyboardInterrupt

    def close(self):
        self._conn.close()


def test_interrupted_snapshot_leaves_nothing_behind(tmp_path, monkeypatch):
    from book_memex.exports import sqlite_snapshot

    lib = _new_library(tmp_path / "lib")
    _drop_migration_record(lib, "add_uri_columns")
    real_connect = sqlite3.connect

    def fake_connect(database, *a, **k):
        conn = real_connect(database, *a, **k)
        if str(database).endswith("library.db"):
            return _FailingSource(conn)
        return conn

    monkeypatch.setattr(sqlite_snapshot.sqlite3, "connect", fake_connect)
    with pytest.raises(KeyboardInterrupt):
        open_guard.snapshot_before_migrate(lib)
    monkeypatch.undo()
    assert list((lib / "backups").iterdir()) == []
    assert open_guard.pending_migrations(lib) == ["add_uri_columns"]


def test_snapshot_is_renamed_into_place_and_stale_partials_are_cleared(tmp_path):
    lib = _new_library(tmp_path / "lib")
    backups = lib / "backups"
    backups.mkdir()
    # What a SIGKILL during an earlier snapshot leaves behind.
    (backups / "library.pre-migrate-20261201T000000Z.db.partial").write_bytes(b"x" * 4096)
    (backups / "library.pre-migrate-20261201T000000Z.db.partial-journal").write_bytes(b"j")
    unrelated = backups / "keep-me.partial"
    unrelated.write_text("not ours")
    _drop_migration_record(lib, "add_uri_columns")

    r = runner.invoke(app, ["lib", "migrate", str(lib)])
    assert r.exit_code == 0, r.output
    names = sorted(p.name for p in backups.iterdir())
    snaps = [n for n in names if n.startswith("library.pre-migrate-") and n.endswith(".db")]
    assert len(snaps) == 1
    assert sorted(set(names) - set(snaps)) == ["keep-me.partial"]
    conn = sqlite3.connect(backups / snaps[0])
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()
