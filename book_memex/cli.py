import os
import sys
import json
import csv
from pathlib import Path
from typing import Optional
from datetime import datetime
import click
import typer

from ._display import clean_block, safe


class _LazyConsole:
    """Defer importing ``rich.console.Console`` until a command prints."""

    def __init__(self, *, stderr: bool = False, bidi: bool = False) -> None:
        self._stderr = stderr
        self._bidi = bidi
        self._real = None

    def _get(self):
        if self._real is None:
            from rich.console import Console
            from ._display import harden
            self._real = harden(Console(stderr=self._stderr), bidi=self._bidi)
        return self._real

    def __getattr__(self, name):
        return getattr(self._get(), name)


class _LazyRichAttr:
    """Defer importing a rich class (Table, Progress, Confirm) until used."""

    def __init__(self, module: str, attr: str) -> None:
        self._module = module
        self._attr = attr
        self._cls = None

    def _get(self):
        if self._cls is None:
            import importlib
            self._cls = getattr(importlib.import_module(self._module), self._attr)
        return self._cls

    def __call__(self, *args, **kwargs):
        return self._get()(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._get(), name)


Progress = _LazyRichAttr("rich.progress", "Progress")
Confirm = _LazyRichAttr("rich.prompt", "Confirm")
Table = _LazyRichAttr("rich.table", "Table")

# Every console below replaces C0, DEL and C1 controls in what it prints (D15).
# Machine formats bypass the consoles through _emit.
_traceback_console = _LazyConsole(stderr=True, bidi=True)
console = _LazyConsole()
err_console = _LazyConsole(stderr=True)


def _print_unwrapped(message: object, *, style: str = "red", prefix: str = "Error: ",
                     out=None) -> None:
    """Print a message that names a path or a command, on lines rich leaves alone."""
    text = prefix + safe(message)
    if style:
        text = f"[{style}]{text}[/{style}]"
    (err_console if out is None else out).print(text, soft_wrap=True)


_logging_configured = False


def _configure_logging(verbose: bool = False) -> None:
    global _logging_configured
    import logging

    if not _logging_configured:
        from rich.console import Console
        from ._display import TerminalSafeRichHandler, harden

        logging.basicConfig(
            level=logging.DEBUG if verbose else logging.INFO,
            format="%(message)s",
            datefmt="[%X]",
            handlers=[TerminalSafeRichHandler(console=harden(Console(stderr=True)), rich_tracebacks=True)],
        )
        _logging_configured = True
    elif verbose:
        logging.getLogger(__name__).setLevel(logging.DEBUG)


class _LazyLogger:
    def __getattr__(self, name):
        import logging

        return getattr(logging.getLogger(__name__), name)


logger = _LazyLogger()


def _on_terminal(stream) -> bool:
    """Whether ``stream`` is an interactive terminal (False if it cannot say)."""
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError):
        return False


def _emit(text: str, *, end: str = "\n") -> None:
    """Write a machine format (JSON, CSV, BibTeX, YAML, an export) to stdout.

    Not through rich, which read ``[...]`` in the data as markup and wrapped
    lines at the console width (a wrapped JSON string is invalid JSON), and
    not through ``typer.echo``, which strips escape sequences from the data
    when stdout is not a terminal. Redirected or piped, the output is
    byte-exact (D15).

    On an interactive terminal it is only being looked at, and the formats
    do not protect it: ``json.dumps`` escapes C0 controls but not C1 or bidi
    controls (with ``ensure_ascii=False``), and BibTeX, CSV and markdown
    escape nothing. There :func:`clean_block` shows each control as U+FFFD,
    keeping newlines and tabs; ``> file`` or ``-o`` gives the exact bytes
    (D15 review F3).

    Every command output written to stdout goes through here, the
    ASCII-only ones too (``json.dumps`` with ``ensure_ascii``, ``key=value``
    counts), which it passes unchanged: one place to audit, and a later
    ``ensure_ascii=False`` stays covered (D15b). Human-facing text goes
    through the hardened ``console`` instead.
    """
    out = sys.stdout
    if _on_terminal(out):
        text = clean_block(text)
    out.write(text + end)
    out.flush()


def _import_headline(outcome, book) -> str:
    """First line printed after a single-file import.

    ``Library.add_book`` returns the existing book for a duplicate, so the
    import outcome, not the return value, says whether anything was
    imported. Re-adding a file of a soft-deleted book leaves that book
    archived (audit 2026-12-17, book-A-B20).
    """
    from .services.import_service import ImportOutcome

    title = safe(book.title or "")
    if outcome == ImportOutcome.ARCHIVED_DUPLICATE:
        return (
            f"[yellow]! Book is archived (soft-deleted): {title}. "
            "Restore it to make it visible again.[/yellow]"
        )
    if outcome == ImportOutcome.DUPLICATE:
        return f"[yellow]○ Already in the library: {title}[/yellow]"
    if outcome == ImportOutcome.ADDED_FORMAT:
        return f"[green]✓ Added a format to: {title}[/green]"
    return f"[green]✓ Imported: {title}[/green]"


def resolve_library_path(library_path: Optional[Path], *, out=None) -> Path:
    """
    Resolve library path with config fallback.

    If library_path is None, attempts to use the default from config.
    Validates that the path exists.

    Args:
        library_path: Optional path provided by user
        out: Console for the error messages (default: stdout). ``mcp``
            passes ``err_console``: its stdout is the JSON-RPC channel.

    Returns:
        Resolved Path to library

    Raises:
        typer.Exit: If no path provided and no default configured,
                   or if path doesn't exist
    """
    from .config import load_config
    from .open_guard import CREATE_COMMAND, show_path

    out = console if out is None else out
    if library_path is None:
        config = load_config()
        if config.library.default_path:
            library_path = Path(config.library.default_path)
        else:
            # One line (closure D12): `mcp` reports on stderr, and a client
            # shows the last line of a failed spawn.
            _print_unwrapped(
                "No library path specified and no default configured. Pass the "
                "library directory, or set a default with "
                "`book-memex config --library-path <path>`.",
                out=out,
            )
            raise typer.Exit(code=1)

    # A config value or a quoted argument can carry a literal "~" (book-B-B26).
    library_path = Path(library_path).expanduser()

    if not library_path.exists():
        _print_unwrapped(
            f"Library not found: {show_path(library_path)}. "
            f"Create one with `{CREATE_COMMAND}`.",
            out=out,
        )
        raise typer.Exit(code=1)

    return library_path


def preload_books(session, books):
    """Batch-load the relationships serializers touch (book-B-P1)."""
    from .eager import preload_books as _preload

    return _preload(session, books)


def open_library(library_path: Path, *, create: bool = False, echo: bool = False):
    """Open a library for a command (book-B-B13).

    Without ``create`` the path must already hold a book-memex
    ``library.db``; nothing is created. When a schema migration is pending, a
    backup-API snapshot goes to ``<library>/backups/`` before the open applies
    it. Errors and notices go to stderr, so ``mcp`` keeps a clean stdout.
    """
    from .open_guard import (
        InsufficientSpaceError, NotALibraryError, describe_snapshot, open_existing,
    )

    def _notice(snapshot, pending):
        _print_unwrapped(describe_snapshot(snapshot, pending), style="yellow", prefix="")

    try:
        return open_existing(library_path, create=create, echo=echo, on_snapshot=_notice)
    except NotALibraryError as exc:
        _print_unwrapped(exc)
        raise typer.Exit(code=1)
    except InsufficientSpaceError as exc:
        _print_unwrapped(f"{exc}. Free some space, then rerun.")
        raise typer.Exit(code=1)


# Main app (rich_markup_mode=None keeps `book-memex --help` free of rich import overhead)
app = typer.Typer(rich_markup_mode=None)

# Command groups
import_app = typer.Typer(help="Import books from various sources", rich_markup_mode=None)
export_app = typer.Typer(help="Export library data to various formats", rich_markup_mode=None)
book_app = typer.Typer(help="Book operations (info, read, rate, favorite, status, tag, purge)", rich_markup_mode=None)
review_app = typer.Typer(help="Manage book reviews", rich_markup_mode=None)
note_app = typer.Typer(help="Manage marginalia (notes, highlights, cross-book observations)", rich_markup_mode=None)
tag_app = typer.Typer(help="Manage hierarchical tags for organizing books", rich_markup_mode=None)
queue_app = typer.Typer(help="Manage reading queue", rich_markup_mode=None)
view_app = typer.Typer(help="Manage views (composable, named subsets of the library)", rich_markup_mode=None)
lib_app = typer.Typer(help="Library management (init, migrate, backup, restore, check)", rich_markup_mode=None)
query_app = typer.Typer(help="Query and discover books (search, list, stats, sql)", rich_markup_mode=None)

# Register command groups
app.add_typer(import_app, name="import")
app.add_typer(export_app, name="export")
app.add_typer(book_app, name="book")
book_app.add_typer(review_app, name="review")  # Nested: book-memex book review ...
app.add_typer(note_app, name="note")
app.add_typer(tag_app, name="tag")
app.add_typer(queue_app, name="queue")
app.add_typer(view_app, name="view")
app.add_typer(lib_app, name="lib")
app.add_typer(query_app, name="query")

@app.callback()
def main(
    ctx: typer.Context,
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Enable verbose mode"),
):
    """
    book-memex - eBook metadata management tool with SQLAlchemy + SQLite backend.

    Manage your ebook library with full-text search, automatic text extraction,
    and hash-based deduplication.
    """
    _configure_logging(verbose=verbose)
    if verbose:
        console.print("[bold green]Verbose mode enabled.[/bold green]")


@app.command()
def about():
    """Display information about book-memex."""
    console.print("[bold cyan]book-memex - eBook Metadata Management Tool[/bold cyan]")
    console.print("")
    console.print("A powerful tool for managing ebook libraries with:")
    console.print("  • SQLAlchemy + SQLite database backend")
    console.print("  • Full-text search (FTS5)")
    console.print("  • Automatic text extraction from PDFs, EPUBs, plaintext")
    console.print("  • Hash-based file deduplication")
    console.print("  • Cover extraction and thumbnails")
    console.print("  • Virtual libraries and personal metadata")
    console.print("")
    console.print("[bold]Library Management:[/bold]")
    console.print("  book-memex lib init <path>          Initialize new library")
    console.print("  book-memex lib migrate              Run database migrations")
    console.print("  book-memex lib backup -o file.tar   Create library backup")
    console.print("  book-memex lib check                Check library integrity")
    console.print("")
    console.print("[bold]Query & Discovery:[/bold]")
    console.print("  book-memex query search <query>     Full-text search")
    console.print("  book-memex query list               List books with filtering")
    console.print("  book-memex query stats              Show library statistics")
    console.print("  book-memex query sql <query>        Raw SQL queries (SELECT only)")
    console.print("")
    console.print("[bold]Command Groups:[/bold]")
    console.print("  book-memex import <subcommand>      Import books (add, folder, calibre, isbn)")
    console.print("  book-memex export <subcommand>      Export library (json, csv, html, opds)")
    console.print("  book-memex book <subcommand>        Book operations (info, read, rate, tag, purge)")
    console.print("  book-memex note <subcommand>        Manage marginalia")
    console.print("  book-memex tag <subcommand>         Manage hierarchical tags")
    console.print("  book-memex queue <subcommand>       Manage reading queue")
    console.print("  book-memex view <subcommand>        Manage views (named library subsets)")
    console.print("")
    console.print("[bold]Interactive:[/bold]")
    console.print("  book-memex serve                    Start web server")
    console.print("")
    console.print("[bold]Getting Started:[/bold]")
    console.print("  1. Initialize: book-memex lib init ~/my-library")
    console.print("  2. Import: book-memex import add book.pdf")
    console.print("  3. Search: book-memex query search 'python'")
    console.print("")
    console.print("For more info: https://github.com/queelius/ebk")


# ============================================================================
# Core Library Commands
# ============================================================================

@lib_app.command()
def init(
    library_path: Path = typer.Argument(..., help="Path to create the library"),
    echo_sql: bool = typer.Option(False, "--echo-sql", help="Echo SQL statements for debugging")
):
    """
    Initialize a new database-backed library.

    This creates a new library directory with SQLite database backend,
    including directories for files, covers, and vector embeddings.

    Example:
        book-memex lib init ~/my-library
    """

    library_path = Path(library_path).expanduser()

    if library_path.exists() and any(library_path.iterdir()):
        console.print(f"[yellow]Warning: Directory {safe(library_path)} already exists and is not empty[/yellow]")
        if not Confirm.ask("Continue anyway?"):
            raise typer.Exit(code=0)

    try:
        lib = open_library(library_path, echo=echo_sql, create=True)
        lib.close()
        console.print(f"[green]✓ Library initialized at {safe(library_path)}[/green]")
        console.print(f"  Database: {safe(library_path / 'library.db')}")
        console.print(f"  Use 'book-memex import' to add books")
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error initializing library: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@lib_app.command()
def migrate(
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    check_only: bool = typer.Option(False, "--check", help="Check which migrations are needed without applying"),
    show_version: bool = typer.Option(False, "--version", "-v", help="Show current schema version"),
    no_backup: bool = typer.Option(False, "--no-backup", help="Skip the pre-migration snapshot of library.db"),
):
    """
    Run database migrations on an existing library.

    This upgrades the database schema to support new features without losing data.
    Migrations are tracked in a schema_versions table for reliable versioning.
    Before anything is applied, a SQLite backup-API snapshot of library.db is
    written to <library>/backups/ (after a free-space check) unless
    --no-backup is given. Other CLI commands take the same snapshot when they
    find a pending migration, before opening applies it; `serve` and `mcp`
    refuse to start until this command has run.

    Examples:
        book-memex lib migrate                    # Migrate default library
        book-memex lib migrate ~/my-library       # Migrate specific library
        book-memex lib migrate --check            # Check pending migrations
        book-memex lib migrate --version          # Show schema version
    """
    from .db.migrations import (
        run_all_migrations, check_migrations, get_engine,
        get_schema_version, CURRENT_SCHEMA_VERSION, get_applied_migrations
    )

    from .open_guard import NotALibraryError, ensure_library

    library_path = resolve_library_path(library_path)
    try:
        # Never migrate somebody else's SQLite file: the migrations wrote
        # schema_versions, tags and book_tags into one before failing.
        ensure_library(library_path)
    except NotALibraryError as exc:
        _print_unwrapped(exc, out=console)
        raise typer.Exit(code=1)

    try:
        engine = get_engine(library_path)

        if show_version:
            current = get_schema_version(engine)
            applied = get_applied_migrations(engine)
            console.print(f"[cyan]Schema version:[/cyan] {current} / {CURRENT_SCHEMA_VERSION}")
            if applied:
                console.print(f"[cyan]Applied migrations:[/cyan]")
                for name in sorted(applied):
                    console.print(f"  • {name}")
            return

        if check_only:
            console.print(f"[cyan]Checking migrations for {safe(library_path)}...[/cyan]")
            results = check_migrations(library_path)
            current = get_schema_version(engine)

            console.print(f"[dim]Schema version: {current} / {CURRENT_SCHEMA_VERSION}[/dim]")

            if not any(results.values()):
                console.print("[green]✓ Database is up-to-date, no migrations needed[/green]")
            else:
                console.print("[yellow]Migrations needed:[/yellow]")
                for name, needed in results.items():
                    if needed:
                        console.print(f"  • {name}")
        else:
            from .open_guard import pending_migrations, snapshot_before_migrate
            pending = pending_migrations(library_path)
            if pending and not no_backup:
                snapshot = snapshot_before_migrate(library_path)
                console.print(f"[cyan]Snapshot of library.db saved to {safe(snapshot)}[/cyan]")
            console.print(f"[cyan]Running migrations on {safe(library_path)}...[/cyan]")
            # The heavy steps (FTS rebuilds, backfills; db.heavy_migrations)
            # take their own snapshot unless --no-backup, or unless the one
            # above was just written.
            results = run_all_migrations(
                library_path,
                snapshot=not no_backup and not pending,
                on_snapshot=lambda p: console.print(f"[cyan]Snapshot of library.db saved to {safe(p)}[/cyan]"),
            )

            applied = [name for name, was_applied in results.items() if was_applied]

            if not applied:
                console.print("[green]✓ Database is up-to-date, no migrations applied[/green]")
            else:
                console.print("[green]✓ Migrations completed successfully:[/green]")
                for name in applied:
                    console.print(f"  • {name}")

            current = get_schema_version(engine)
            console.print(f"[dim]Schema version: {current} / {CURRENT_SCHEMA_VERSION}[/dim]")

    except typer.Exit:
        raise
    except Exception as e:
        from .db.heavy_migrations import RetiredTablesNotEmptyError
        from .open_guard import InsufficientSpaceError

        _print_unwrapped(e, prefix="Error during migration: ", out=console)
        if not isinstance(e, (RetiredTablesNotEmptyError, InsufficientSpaceError)):
            # An expected refusal is its message; anything else gets the trace.
            logger.exception("Migration failed")
        raise typer.Exit(code=1)


@lib_app.command("repair-content")
def repair_content_cmd(
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    force: bool = typer.Option(False, "--force", help="Re-extract files that are already current"),
    limit: Optional[int] = typer.Option(None, "--limit", min=1, help="Stop after this many extractions (run again to continue)"),
    workers: int = typer.Option(1, "--workers", min=1, help="Parallel extraction worker processes"),
    include_archived: bool = typer.Option(False, "--include-archived", help="Also index files of archived books"),
    finalize: bool = typer.Option(False, "--finalize", help="Drop the legacy text_chunks table and VACUUM (after every file is indexed; stop mcp/serve first)"),
    status_only: bool = typer.Option(False, "--status", help="Report coverage and pending files; change nothing"),
):
    """
    Rebuild the per-segment content index, resumably (audit book-A-B2).

    Re-extracts every live file whose index is missing or from an older
    extractor, every format of every book, committing per file: stop it at
    any time and run it again to continue. Files already current are
    skipped (use --force to redo them). With --finalize, once nothing is
    pending, the legacy text_chunks table is dropped and the database
    VACUUMed, after a free-space check and a backup-API snapshot. Prints a
    JSON report. `python -m book_memex.services.content_repair` is the
    same command.
    """
    import json as _json
    from .db.heavy_migrations import InsufficientSpaceError
    from .services.content_repair import RepairIncompleteError, run_repair_command

    if finalize and status_only:
        err_console.print("[red]Error: --status and --finalize cannot be combined[/red]")
        raise typer.Exit(code=1)
    library_path = resolve_library_path(library_path)

    def progress(done, total, file_row, result):
        if result is not None:
            err_console.print(f"[dim]{done}/{total} file {file_row.id} ({safe(file_row.format)}): {result.status}[/dim]")

    opener = None
    if finalize:
        from .open_guard import NotALibraryError, ensure_library

        try:
            ensure_library(library_path)
        except NotALibraryError as exc:
            _print_unwrapped(exc)
            raise typer.Exit(code=1)
    else:
        opener = open_library
    try:
        out = run_repair_command(
            library_path, status=status_only, finalize=finalize, force=force,
            limit=limit, workers=workers, include_archived=include_archived,
            open_library=opener, progress=progress,
        )
    except (RepairIncompleteError, InsufficientSpaceError) as exc:
        _print_unwrapped(exc, prefix="")
        raise typer.Exit(code=1)
    _emit(_json.dumps(out, indent=2))


@lib_app.command("journal-mode")
def journal_mode_cmd(
    mode: str = typer.Argument(..., help="wal or delete"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
):
    """
    Switch library.db between WAL and the rollback journal (opt-in).

    WAL lets readers and one writer work at once and, with synchronous=NORMAL,
    saves an fsync per commit; it leaves -wal/-shm files next to the database
    while it is open. Run with no other process using the library.
    """
    from .db.heavy_migrations import set_journal_mode

    library_path = resolve_library_path(library_path)
    try:
        got = set_journal_mode(library_path, mode)
    except (ValueError, FileNotFoundError) as exc:
        console.print(f"[red]{safe(exc)}[/red]")
        raise typer.Exit(code=1)
    console.print(f"journal_mode={got}")


@lib_app.command()
def backup(
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    output: Path = typer.Option(..., "--output", "-o", help="Output backup file (.tar.gz or .zip)"),
    include_files: bool = typer.Option(True, "--include-files/--db-only", help="Include book files (or just database)"),
    include_covers: bool = typer.Option(True, "--include-covers/--no-covers", help="Include cover images"),
):
    """
    Create a backup of the library.

    Creates a compressed archive containing the database and optionally
    book files and covers. The database is captured with SQLite's backup
    API, so the copy is consistent even while `serve` or `mcp-serve` is
    writing.

    Examples:
        book-memex lib backup -o library-backup.tar.gz
        book-memex lib backup -o backup.zip --db-only           # Database only (small)
        book-memex lib backup ~/my-library -o full-backup.tar.gz
    """
    import tarfile
    import tempfile
    import zipfile
    from .exports.sqlite_snapshot import snapshot_sqlite

    library_path = resolve_library_path(library_path)
    output = output.expanduser()

    db_path = library_path / "library.db"
    files_dir = library_path / "files"
    covers_dir = library_path / "covers"

    if not db_path.exists():
        console.print(f"[red]Error: Database not found: {safe(db_path)}[/red]")
        raise typer.Exit(code=1)

    # Determine archive type
    output_str = str(output).lower()
    is_tar = output_str.endswith('.tar.gz') or output_str.endswith('.tgz')
    is_zip = output_str.endswith('.zip')

    if not is_tar and not is_zip:
        console.print("[red]Error: Output must be .tar.gz, .tgz, or .zip[/red]")
        raise typer.Exit(code=1)

    # An archive written under files/ or covers/ would be swept into itself.
    out_resolved = output.resolve()
    for managed in (files_dir, covers_dir):
        if out_resolved.is_relative_to(managed.resolve()):
            console.print(f"[red]Error: Output must not be inside {safe(managed)}[/red]")
            raise typer.Exit(code=1)

    try:
        console.print(f"[cyan]Creating backup of {safe(library_path)}...[/cyan]")

        file_count = 0
        total_size = 0

        with tempfile.TemporaryDirectory(prefix="book-memex-backup-") as tmpdir:
            console.print("  Snapshotting database...")
            snapshot = snapshot_sqlite(db_path, Path(tmpdir) / "library.db")

            members = [(snapshot, "library.db")]
            if include_files and files_dir.exists():
                members += [
                    (f, f"files/{f.relative_to(files_dir)}")
                    for f in sorted(files_dir.rglob("*")) if f.is_file()
                ]
            if include_covers and covers_dir.exists():
                members += [
                    (f, f"covers/{f.relative_to(covers_dir)}")
                    for f in sorted(covers_dir.rglob("*")) if f.is_file()
                ]

            if include_files or include_covers:
                console.print("  Adding book files and covers...")
            if is_tar:
                with tarfile.open(output, "w:gz") as tar:
                    for src, arcname in members:
                        tar.add(src, arcname=arcname)
                        total_size += src.stat().st_size
                        file_count += 1
            else:
                with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as zf:
                    for src, arcname in members:
                        zf.write(src, arcname)
                        total_size += src.stat().st_size
                        file_count += 1

        backup_size = output.stat().st_size

        console.print(f"\n[green]✓ Backup created: {safe(output)}[/green]")
        console.print(f"  Files: {file_count}")
        console.print(f"  Original size: {total_size / 1024 / 1024:.1f} MB")
        console.print(f"  Backup size: {backup_size / 1024 / 1024:.1f} MB")

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error creating backup: {safe(e)}[/red]")
        raise typer.Exit(code=1)


def _extract_backup(backup_file: Path, dest: Path) -> None:
    """Extract a ``lib backup`` archive into ``dest`` without escaping it.

    Tar members go through the ``data`` extraction filter (no absolute paths,
    no ``..``, no links that leave ``dest``, no device files). Zip members are
    checked the same way before extraction.
    """
    import tarfile
    import zipfile

    dest_resolved = dest.resolve()

    def _inside(name: str) -> bool:
        target = (dest_resolved / name).resolve()
        return target == dest_resolved or target.is_relative_to(dest_resolved)

    name = str(backup_file).lower()
    if name.endswith(('.tar.gz', '.tgz')):
        with tarfile.open(backup_file, "r:gz") as tar:
            if hasattr(tarfile, "data_filter"):
                tar.extractall(dest, filter="data")
            else:  # pragma: no cover - Python without PEP 706 backport
                members = tar.getmembers()
                for m in members:
                    if not (m.isfile() or m.isdir()) or not _inside(m.name):
                        raise ValueError(f"unsafe archive member: {m.name!r}")
                tar.extractall(dest, members=members)
    elif name.endswith('.zip'):
        with zipfile.ZipFile(backup_file, 'r') as zf:
            for member in zf.namelist():
                if not _inside(member):
                    raise ValueError(f"unsafe archive member: {member!r}")
            zf.extractall(dest)
    else:
        raise ValueError("backup must be a .tar.gz, .tgz or .zip file")


# Signatures of the pre-fix plaintext path heuristic (book-B-B22, M1): it took
# the author from the first component of an absolute path and the title from
# the parent directory, so a file under /home/... was credited to "home" and
# every untitled upload saved under /tmp was titled and authored "tmp".
# `lib check --identity` reports books carrying them; nothing is changed.
_LEGACY_PATH_AUTHORS = frozenset({
    "home", "tmp", "Users", "mnt", "media", "var", "opt", "srv", "root",
    "Volumes", "private", "run", "data",
})
_LEGACY_PATH_TITLES = frozenset({"tmp"})


def _free_backup_name(target: Path) -> Path:
    """``<target>.bak-<timestamp>``, with ``-2``, ``-3``... if that name is taken.

    Two restores within one second used to pick the same name, and the
    rename onto the existing ``.bak`` directory failed (book-B review R4).
    """
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = target.with_name(f"{target.name}.bak-{stamp}")
    n = 2
    while os.path.lexists(candidate):
        candidate = target.with_name(f"{target.name}.bak-{stamp}-{n}")
        n += 1
    return candidate


@lib_app.command()
def restore(
    backup_file: Path = typer.Argument(..., help="Backup file to restore (.tar.gz or .zip)"),
    library_path: Path = typer.Argument(..., help="Target library path (will be created)"),
    force: bool = typer.Option(False, "--force", "-f", help="Replace an existing library (the old one is kept as a .bak directory)"),
):
    """
    Restore a library from backup.

    The archive is extracted into a temporary directory next to the target
    and its database is checked with `PRAGMA integrity_check` first. Only a
    backup that passes replaces the target, by rename. With --force, an
    existing library is renamed to `<name>.bak-<timestamp>` rather than
    deleted, so a bad restore never loses the current library.

    Examples:
        book-memex lib restore backup.tar.gz ~/restored-library
        book-memex lib restore backup.zip ~/my-library --force   # Replace existing
    """
    import shutil
    import tempfile
    from .exports.sqlite_snapshot import integrity_ok

    backup_file = backup_file.expanduser()
    library_path = library_path.expanduser()

    if not backup_file.is_file():
        console.print(f"[red]Error: Backup file not found: {safe(backup_file)}[/red]")
        raise typer.Exit(code=1)

    target = library_path.resolve()
    backup_resolved = backup_file.resolve()
    if backup_resolved.is_relative_to(target):
        console.print(
            f"[red]Error: The backup file is inside the target library ({safe(target)}).[/red]"
        )
        console.print("[yellow]Move the backup outside the library, then restore.[/yellow]")
        raise typer.Exit(code=1)

    if target.exists() and not force:
        console.print(f"[red]Error: Library path exists: {safe(library_path)}[/red]")
        console.print("[yellow]Use --force to replace it (the old library is kept as a .bak directory)[/yellow]")
        raise typer.Exit(code=1)

    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{target.name}.restore-", dir=target.parent))

    console.print(f"[cyan]Restoring from {safe(backup_file)}...[/cyan]")
    try:
        _extract_backup(backup_file, staging)
        ok, detail = integrity_ok(staging / "library.db")
        if not ok:
            raise ValueError(detail)
    except Exception as e:
        shutil.rmtree(staging, ignore_errors=True)
        console.print(f"[red]Error restoring backup: {safe(e)}[/red]")
        console.print("[yellow]Nothing was changed.[/yellow]")
        raise typer.Exit(code=1)

    previous = None
    if target.exists():
        previous = _free_backup_name(target)
        try:
            os.rename(target, previous)
        except OSError as e:
            # Nothing moved yet (EBUSY on a mount point, a name taken in a
            # race...). The staging copy can be as large as the library, so
            # never leave it behind.
            shutil.rmtree(staging, ignore_errors=True)
            console.print(f"[red]Error restoring backup: cannot move the existing library aside: {safe(e)}[/red]")
            console.print("[yellow]Nothing was changed.[/yellow]")
            raise typer.Exit(code=1)
        try:
            os.rename(staging, target)
        except OSError as e:
            shutil.rmtree(staging, ignore_errors=True)
            console.print(f"[red]Error restoring backup: {safe(e)}[/red]")
            try:
                os.rename(previous, target)
            except OSError as back_err:
                console.print(
                    f"[red]Could not move the existing library back ({safe(back_err)}); "
                    f"it is intact at {safe(previous)}[/red]"
                )
            else:
                console.print("[yellow]The existing library was put back unchanged.[/yellow]")
            raise typer.Exit(code=1)
    else:
        try:
            os.rename(staging, target)
        except OSError as e:
            shutil.rmtree(staging, ignore_errors=True)
            console.print(f"[red]Error restoring backup: {safe(e)}[/red]")
            console.print("[yellow]Nothing was changed.[/yellow]")
            raise typer.Exit(code=1)

    console.print(f"\n[green]✓ Library restored to: {safe(library_path)}[/green]")
    if previous is not None:
        console.print(f"  Previous library kept at: {safe(previous)}")
        console.print("  [dim]Delete it once you have checked the restored library.[/dim]")

    try:
        lib = open_library(target)
        book_count = lib.query().count()
        lib.close()
        console.print(f"  Books: {book_count}")
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[yellow]Restored, but could not open the library: {safe(e)}[/yellow]")
        raise typer.Exit(code=1)


@lib_app.command()
def check(
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    fix: bool = typer.Option(False, "--fix", help="Attempt to fix issues (remove orphan DB entries)"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show all files, not just issues"),
    identity: bool = typer.Option(False, "--identity", help="Report books whose stored unique_id no longer matches the canonical generator, and books that look like several books merged into one"),
    verify_hashes: bool = typer.Option(False, "--verify-hashes", help="Re-hash every file (SHA-256) and compare with the stored hash; reads the whole library"),
):
    """
    Check library integrity and report issues.

    Checks for:
    - Missing files: Database entries pointing to non-existent files
    - Orphan files: Files on disk not tracked in database
    - Books without files: Book entries with no associated files
    - Hash mismatches (--verify-hashes): files whose content no longer
      matches the SHA-256 stored at import (bit rot, edits)
    - Identity drift (--identity): rows whose stored unique_id differs from
      what the canonical generator would produce today, plus books that
      look like unrelated books merged into one record (two files of one
      format, or an author/title such as "home" or "tmp" taken from a file
      path by older imports)

    Examples:
        book-memex lib check                    # Check default library
        book-memex lib check ~/my-library       # Check specific library
        book-memex lib check --fix              # Remove orphan DB entries
        book-memex lib check --verbose          # Show all checked files
        book-memex lib check --verify-hashes    # Also re-hash every file
        book-memex lib check --identity         # Reconcile durable IDs
    """
    import os

    library_path = resolve_library_path(library_path)

    if identity:
        from .db.models import Book
        from .ident import CONTENT_ID_PREFIX, compute_unique_id, content_unique_id

        lib = open_library(library_path)
        try:
            mismatches = []
            merged = []
            path_derived = []
            for book in lib.session.query(Book).all():
                meta = {
                    "title": book.title,
                    "creators": [a.name for a in book.authors],
                    "identifiers": {
                        i.scheme: i.value for i in book.identifiers
                    },
                }
                expected = compute_unique_id(meta)
                if book.unique_id.startswith(CONTENT_ID_PREFIX):
                    # Untitled imports take their id from the first file's hash.
                    content_ids = {content_unique_id(f.file_hash) for f in book.files}
                    if book.unique_id in content_ids:
                        expected = book.unique_id
                if book.unique_id != expected:
                    mismatches.append((book.id, book.unique_id, expected, book.title))

                # Before the identity fix (book-B-M1), untitled files in one
                # folder, and every untitled upload, were attached to one book
                # as extra "formats". Two files of the same format in one book
                # is the tell-tale sign.
                formats = [(f.format or "").lower() for f in book.files]
                dup_formats = sorted({fmt for fmt in formats if formats.count(fmt) > 1})
                if dup_formats:
                    merged.append((book.id, book.title, len(formats), dup_formats))

                # The same heuristic also merged untitled files of *different*
                # formats, and its signature is in the metadata itself: the
                # author was the first absolute path component ("home",
                # "tmp", "Users"...) and every untitled temp-file upload was
                # titled "tmp".
                path_authors = sorted(
                    a.name for a in book.authors if a.name in _LEGACY_PATH_AUTHORS
                )
                path_title = book.title in _LEGACY_PATH_TITLES
                if path_authors or path_title:
                    path_derived.append(
                        (book.id, book.title, path_authors, path_title, sorted(set(formats)), len(formats))
                    )

            if not mismatches:
                console.print("[green]✓ All book unique_ids match the canonical generator[/green]")
            else:
                console.print(
                    f"[yellow]{len(mismatches)} book(s) have a unique_id that no longer "
                    f"matches the generator:[/yellow]"
                )
                for bid, stored, expected, title in mismatches:
                    console.print(f"  • [{bid}] {safe(title)}")
                    console.print(f"      stored:   {safe(stored)}")
                    console.print(f"      expected: {safe(expected)}")
                console.print(
                    "\n[dim]These are not auto-fixed: changing a unique_id would break "
                    "existing book-memex://book/<id> references in trails and marginalia.[/dim]"
                )

            if not merged:
                console.print("[green]✓ No book has two files of the same format[/green]")
            else:
                console.print(
                    f"\n[yellow]{len(merged)} book(s) hold several files of one format; "
                    f"they may be distinct books merged into one record:[/yellow]"
                )
                for bid, title, count, dups in merged:
                    console.print(f"  • [{bid}] {safe(title)}: {count} files ({safe(', '.join(dups))} repeated)")
                console.print(
                    "\n[dim]Review them with `book-memex book info <id>`. Nothing is split "
                    "automatically.[/dim]"
                )

            if not path_derived:
                console.print("[green]✓ No book has a path-derived author or title[/green]")
            else:
                console.print(
                    f"\n[yellow]{len(path_derived)} book(s) carry an author or title taken from a "
                    f"file path by older imports; they may be misattributed, or several "
                    f"untitled files merged into one record:[/yellow]"
                )
                for bid, title, authors, by_title, fmts, count in path_derived:
                    signs = [f"author '{a}'" for a in authors]
                    if by_title:
                        signs.append(f"title '{title}'")
                    console.print(
                        f"  • [{bid}] {safe(title)}: {count} file(s) ({safe(', '.join(fmts) or 'none')}); "
                        f"{safe(', '.join(signs))}"
                    )
                console.print(
                    "\n[dim]Fix the metadata with `book-memex book edit <id>`. The book's id is "
                    "kept, so existing references stay valid.[/dim]"
                )
            return
        finally:
            lib.close()

    try:
        lib = open_library(library_path)
        files_dir = library_path / "files"

        issues = {
            "missing_files": [],
            "orphan_files": [],
            "books_without_files": [],
            "hash_mismatches": [],
        }

        console.print(f"[cyan]Checking library integrity: {safe(library_path)}[/cyan]\n")

        # Get all files from database
        from .db.models import File, Book
        db_files = lib.session.query(File).all()
        db_file_paths = {f.path for f in db_files}

        # Check for missing files
        console.print("[bold]Checking for missing files...[/bold]")
        for f in db_files:
            file_path = library_path / f.path
            if not file_path.exists():
                issues["missing_files"].append({
                    "id": f.id,
                    "path": f.path,
                    "book_id": f.book_id,
                })
                console.print(f"  [red]✗ Missing: {safe(f.path)}[/red]")
            elif verbose:
                console.print(f"  [green]✓ {safe(f.path)}[/green]")

        # Check for orphan files on disk
        console.print("\n[bold]Checking for orphan files...[/bold]")
        if files_dir.exists():
            for root, dirs, files in os.walk(files_dir):
                for filename in files:
                    full_path = Path(root) / filename
                    rel_path = str(full_path.relative_to(library_path))

                    if rel_path not in db_file_paths:
                        issues["orphan_files"].append(rel_path)
                        console.print(f"  [yellow]? Orphan: {safe(rel_path)}[/yellow]")
                    elif verbose:
                        console.print(f"  [green]✓ {safe(rel_path)}[/green]")

        # Re-hash files on request (streams every byte, so opt-in).
        if verify_hashes:
            console.print("\n[bold]Verifying file hashes...[/bold]")
            for f in db_files:
                file_path = library_path / f.path
                if not file_path.exists():
                    continue  # already reported as missing
                actual = File.compute_hash(file_path)
                if actual != f.file_hash:
                    issues["hash_mismatches"].append({
                        "id": f.id,
                        "path": f.path,
                        "book_id": f.book_id,
                    })
                    console.print(f"  [red]✗ Hash mismatch: {safe(f.path)}[/red]")
                elif verbose:
                    console.print(f"  [green]✓ {safe(f.path)}[/green]")

        # Check for books without files
        console.print("\n[bold]Checking for books without files...[/bold]")
        books_without_files = lib.session.query(Book).filter(
            ~Book.files.any()
        ).all()

        for book in books_without_files:
            issues["books_without_files"].append({
                "id": book.id,
                "title": book.title,
            })
            console.print(f"  [yellow]? Book #{book.id}: {safe(book.title[:50])}[/yellow]")

        # Summary
        console.print("\n[bold]Summary:[/bold]")
        total_issues = sum(len(v) for v in issues.values())

        if total_issues == 0:
            console.print("[green]✓ No issues found![/green]")
        else:
            console.print(f"[yellow]Found {total_issues} issue(s):[/yellow]")
            if issues["missing_files"]:
                console.print(f"  • Missing files: {len(issues['missing_files'])}")
            if issues["orphan_files"]:
                console.print(f"  • Orphan files: {len(issues['orphan_files'])}")
            if issues["books_without_files"]:
                console.print(f"  • Books without files: {len(issues['books_without_files'])}")
            if issues["hash_mismatches"]:
                console.print(f"  • Hash mismatches: {len(issues['hash_mismatches'])}")

        # Fix issues if requested
        if fix and issues["missing_files"]:
            console.print("\n[cyan]Fixing missing file entries...[/cyan]")
            for item in issues["missing_files"]:
                file_obj = lib.session.get(File, item["id"])
                if file_obj:
                    lib.session.delete(file_obj)
                    console.print(f"  [dim]Removed DB entry for: {safe(item['path'])}[/dim]")
            lib.session.commit()
            console.print("[green]✓ Fixed missing file entries[/green]")

        lib.close()

        # Exit with error code if issues found
        if total_issues > 0 and not fix:
            raise typer.Exit(code=1)

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error checking library: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@import_app.command(name="add")
def import_add(
    file_path: Path = typer.Argument(..., help="Path to ebook file"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    title: Optional[str] = typer.Option(None, "--title", "-t", help="Book title"),
    authors: Optional[str] = typer.Option(None, "--authors", "-a", help="Authors (comma-separated)"),
    subjects: Optional[str] = typer.Option(None, "--subjects", "-s", help="Subjects/tags (comma-separated)"),
    language: Optional[str] = typer.Option(
        None, "--language", "-l",
        help="Language code (default: the language found in the file, else 'en')"),
    no_text: bool = typer.Option(False, "--no-text", help="Skip text extraction"),
    no_cover: bool = typer.Option(False, "--no-cover", help="Skip cover extraction"),
    auto_metadata: bool = typer.Option(True, "--auto-metadata/--no-auto-metadata", help="Extract metadata from file")
):
    """
    Import a single ebook file into the library.

    Extracts metadata, text, and cover images automatically unless disabled.
    Supports PDF, EPUB, MOBI, and plaintext files.
    If no library path is specified, uses the default from config.

    Examples:
        book-memex import add book.pdf                    # Uses config default
        book-memex import add book.pdf ~/my-library
        book-memex import add book.epub --title "My Book" --authors "Author Name"
    """
    from .extract_metadata import extract_metadata

    if not file_path.exists():
        console.print(f"[red]Error: File not found: {safe(file_path)}[/red]")
        raise typer.Exit(code=1)

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path, create=True)

        # Build metadata dict
        metadata = {}

        # Auto-extract metadata from file if enabled
        if auto_metadata:
            extracted = extract_metadata(str(file_path))
            metadata.update(extracted)

        # Override with CLI arguments. Naming the book replaces the
        # content-hash identity used for untitled files.
        from .extract_metadata import apply_metadata_overrides
        apply_metadata_overrides(
            metadata,
            title=title,
            creators=[a.strip() for a in authors.split(',')] if authors else None,
        )
        if subjects:
            metadata['subjects'] = [s.strip() for s in subjects.split(',')]
        # An explicit --language wins; otherwise the file's own language is
        # kept (the old default 'en' overwrote it), with 'en' as the fallback.
        if language:
            metadata['language'] = language
        elif not metadata.get('language'):
            metadata['language'] = 'en'

        # Ensure title exists. With no name at all, the id comes from the
        # file content so unrelated files with one stem do not merge.
        if not metadata.get('title'):
            metadata['title'] = file_path.stem
            if not metadata.get('creators'):
                from .db.models import File as _File
                from .ident import IDENTITY_HASH_KEY
                metadata[IDENTITY_HASH_KEY] = _File.compute_hash(file_path)

        # Import book
        book = lib.add_book(
            file_path,
            metadata,
            extract_text=not no_text,
            extract_cover=not no_cover
        )

        if book:
            console.print(_import_headline(lib.last_import_outcome, book))
            console.print(f"  ID: {book.id}")
            console.print(f"  Authors: {safe(', '.join(a.name for a in book.authors))}")
            console.print(f"  Files: {len(book.files)}")
        else:
            console.print("[yellow]Import failed or book already exists[/yellow]")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error importing book: {safe(e)}[/red]")
        logger.exception("Import error details:")
        raise typer.Exit(code=1)


@import_app.command(name="calibre")
def import_calibre(
    calibre_path: Path = typer.Argument(..., help="Path to Calibre library"),
    library_path: Path = typer.Argument(..., help="Path to book-memex library"),
    limit: Optional[int] = typer.Option(None, "--limit", help="Limit number of books to import")
):
    """
    Import books from a Calibre library.

    Reads Calibre's metadata.opf files and imports ebooks with full metadata.
    Supports all Calibre-managed formats (PDF, EPUB, MOBI, etc.).

    Examples:
        book-memex import calibre ~/Calibre/Library ~/my-library
        book-memex import calibre ~/Calibre/Library ~/my-library --limit 100
    """

    if not calibre_path.exists():
        console.print(f"[red]Error: Calibre library not found: {safe(calibre_path)}[/red]")
        raise typer.Exit(code=1)

    if not library_path.exists():
        # The path is named once, never pasted into the suggested command
        # (closure D13); the command also had the wrong name (`init`).
        from .open_guard import CREATE_COMMAND, show_path
        _print_unwrapped(
            f"Library not found: {show_path(library_path)}. "
            f"Initialize a library first with `{CREATE_COMMAND}`.",
            out=console,
        )
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path, create=True)

        # Find all metadata.opf files
        console.print(f"Scanning Calibre library...")
        opf_files = list(calibre_path.rglob("metadata.opf"))

        if limit:
            opf_files = opf_files[:limit]

        console.print(f"Found {len(opf_files)} books in Calibre library")

        if len(opf_files) == 0:
            console.print("[yellow]No books found. Make sure this is a Calibre library directory.[/yellow]")
            lib.close()
            raise typer.Exit(code=0)

        from .calibre_import import OUTCOME_TALLY

        counts = {"imported": 0, "duplicates": 0, "archived": 0}
        failed = 0

        with Progress() as progress:
            task = progress.add_task("[green]Importing...", total=len(opf_files))

            for opf_path in opf_files:
                try:
                    book = lib.add_calibre_book(opf_path)
                    if book:
                        # Counted by what the import did, as REST does: a
                        # duplicate is not an import (book-B-B18).
                        outcome = lib.last_import_outcome
                        counts[OUTCOME_TALLY.get(getattr(outcome, "value", outcome), "imported")] += 1
                    else:
                        failed += 1
                except Exception as e:
                    failed += 1
                    logger.debug(f"Failed to import {opf_path.parent.name}: {e}")

                progress.advance(task)

        console.print(f"[green]✓ Import complete[/green]")
        console.print(f"  Successfully imported: {counts['imported']}")
        if counts["duplicates"]:
            console.print(f"  Already in the library: {counts['duplicates']}")
        if counts["archived"]:
            console.print(
                f"  Files of archived books (left archived): {counts['archived']}"
            )
        if failed > 0:
            console.print(f"  Failed: {failed}")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error importing Calibre library: {safe(e)}[/red]")
        logger.exception("Calibre import error details:")
        raise typer.Exit(code=1)


@import_app.command(name="folder")
def import_folder(
    folder_path: Path = typer.Argument(..., help="Path to folder containing ebooks"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to book-memex library (uses config default if not specified)"),
    recursive: bool = typer.Option(True, "--recursive/--no-recursive", "-r", help="Search subdirectories recursively"),
    extensions: Optional[str] = typer.Option("pdf,epub,mobi,azw3,txt", "--extensions", "-e", help="File extensions to import (comma-separated)"),
    limit: Optional[int] = typer.Option(None, "--limit", help="Limit number of books to import"),
    no_text: bool = typer.Option(False, "--no-text", help="Skip text extraction"),
    no_cover: bool = typer.Option(False, "--no-cover", help="Skip cover extraction"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be imported without importing"),
    resume: bool = typer.Option(True, "--resume/--no-resume", help="Skip files already in library (by hash)"),
    log_failures: Optional[Path] = typer.Option(None, "--log-failures", help="Log failed imports to file for retry"),
):
    """
    Import all ebook files from a folder (batch import).

    Scans a directory for ebook files and imports them with automatic
    metadata extraction. Useful for importing large collections.

    Features:
    - Progress bar with ETA
    - Automatic resume (skips files already imported by hash)
    - Failure logging for later retry

    Examples:
        book-memex import folder ~/Downloads/Books ~/my-library
        book-memex import folder ~/Books ~/my-library --no-recursive
        book-memex import folder ~/Books ~/my-library --extensions pdf,epub --limit 100
        book-memex import folder ~/Books ~/my-library --dry-run      # Preview only
        book-memex import folder ~/Books ~/my-library --log-failures failed.txt
    """
    from .extract_metadata import extract_metadata
    import hashlib
    import time

    if not folder_path.exists():
        console.print(f"[red]Error: Folder not found: {safe(folder_path)}[/red]")
        raise typer.Exit(code=1)

    if not folder_path.is_dir():
        console.print(f"[red]Error: Not a directory: {safe(folder_path)}[/red]")
        raise typer.Exit(code=1)

    library_path = resolve_library_path(library_path)

    if not library_path.exists():
        # The path is named once, never pasted into the suggested command
        # (closure D13); the command also had the wrong name (`init`).
        from .open_guard import CREATE_COMMAND, show_path
        _print_unwrapped(
            f"Library not found: {show_path(library_path)}. "
            f"Initialize a library first with `{CREATE_COMMAND}`.",
            out=console,
        )
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path, create=True)

        # Parse extensions
        ext_list = [f".{ext.strip().lower()}" for ext in extensions.split(",")]

        # Find all ebook files
        console.print(f"[cyan]Scanning folder for ebooks...[/cyan]")
        ebook_files = []

        if recursive:
            for ext in ext_list:
                ebook_files.extend(folder_path.rglob(f"*{ext}"))
        else:
            for ext in ext_list:
                ebook_files.extend(folder_path.glob(f"*{ext}"))

        # Remove duplicates and sort
        ebook_files = sorted(set(ebook_files))

        if limit:
            ebook_files = ebook_files[:limit]

        console.print(f"Found {len(ebook_files)} ebook files")

        if len(ebook_files) == 0:
            console.print("[yellow]No ebook files found.[/yellow]")
            lib.close()
            raise typer.Exit(code=0)

        # Get existing hashes for resume capability
        existing_hashes = set()
        if resume:
            from .db.models import File
            existing_hashes = {f.file_hash for f in lib.session.query(File.file_hash).all() if f.file_hash}
            if existing_hashes:
                console.print(f"[dim]Resume mode: {len(existing_hashes)} files already in library[/dim]")

        # Dry run mode
        if dry_run:
            console.print("\n[yellow]Dry run mode - no files will be imported[/yellow]\n")
            for fp in ebook_files[:20]:  # Show first 20
                console.print(f"  • {safe(fp.name)}")
            if len(ebook_files) > 20:
                console.print(f"  ... and {len(ebook_files) - 20} more")
            lib.close()
            return

        imported = 0
        failed = 0
        skipped = 0
        failed_files = []
        start_time = time.time()

        with Progress(
            "[progress.description]{task.description}",
            "[progress.percentage]{task.percentage:>3.0f}%",
            "•",
            "[progress.completed]{task.completed}/{task.total}",
            "•",
            "ETA: [cyan]{task.fields[eta]}[/cyan]",
        ) as progress:
            task = progress.add_task("[cyan]Importing...", total=len(ebook_files), eta="calculating...")

            for idx, file_path in enumerate(ebook_files):
                # Calculate ETA
                elapsed = time.time() - start_time
                if idx > 0:
                    per_file = elapsed / idx
                    remaining = (len(ebook_files) - idx) * per_file
                    eta = f"{int(remaining // 60)}m {int(remaining % 60)}s"
                else:
                    eta = "calculating..."

                progress.update(task, description=f"[cyan]{safe(file_path.name[:40])}", eta=eta)

                try:
                    # Check if already imported (by hash) for resume
                    if resume and existing_hashes:
                        file_hash = hashlib.sha256(file_path.read_bytes()).hexdigest()
                        if file_hash in existing_hashes:
                            skipped += 1
                            progress.advance(task)
                            continue

                    # Extract metadata
                    metadata = extract_metadata(str(file_path))

                    # Ensure title exists
                    if 'title' not in metadata or not metadata['title']:
                        metadata['title'] = file_path.stem

                    # Import book
                    book = lib.add_book(
                        file_path,
                        metadata,
                        extract_text=not no_text,
                        extract_cover=not no_cover
                    )

                    if book:
                        imported += 1
                    else:
                        skipped += 1  # Already exists

                except Exception as e:
                    failed += 1
                    failed_files.append((str(file_path), str(e)))
                    logger.debug(f"Failed to import {file_path}: {e}")

                progress.advance(task)

        elapsed = time.time() - start_time

        # Summary
        console.print(f"\n[bold]Import Summary:[/bold]")
        console.print(f"  ✓ Imported: [green]{imported}[/green]")
        console.print(f"  ○ Skipped (duplicates): [dim]{skipped}[/dim]")
        if failed > 0:
            console.print(f"  ✗ Failed: [red]{failed}[/red]")
        console.print(f"  Time: {int(elapsed // 60)}m {int(elapsed % 60)}s")

        # Log failures to file if requested
        if log_failures and failed_files:
            with open(log_failures, 'w') as f:
                for path, error in failed_files:
                    f.write(f"{path}\t{error}\n")
            console.print(f"\n[dim]Failed imports logged to: {safe(log_failures)}[/dim]")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error importing folder: {safe(e)}[/red]")
        logger.exception("Folder import error details:")
        raise typer.Exit(code=1)


@import_app.command(name="url")
def import_url(
    url: str = typer.Argument(..., help="URL to download ebook from"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    no_text: bool = typer.Option(False, "--no-text", help="Skip text extraction"),
    no_cover: bool = typer.Option(False, "--no-cover", help="Skip cover extraction")
):
    """
    Import an ebook from a URL.

    Downloads the ebook file from the given URL and imports it into the library.
    Supports PDF, EPUB, MOBI, and other common ebook formats.

    Examples:
        book-memex import url https://example.com/book.epub
        book-memex import url https://example.com/book.pdf ~/my-library
    """
    import httpx
    from . import remote_import

    library_path = resolve_library_path(library_path)

    if not url.startswith(('http://', 'https://')):
        console.print("[red]Error: Invalid URL. Must start with http:// or https://[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path, create=True)
        try:
            console.print(f"Downloading from: {safe(url)}")
            # Streamed into a private temp dir under the original file name;
            # removed on every path (book-B-B25).
            with remote_import.download_dir() as tmp_dir:
                with httpx.Client(follow_redirects=True, timeout=60.0) as client:
                    tmp_path = remote_import.download(url, tmp_dir, client=client)
                size_kb = tmp_path.stat().st_size / 1024
                console.print(f"Downloaded: {safe(tmp_path.name)} ({size_kb:.1f} KB)")
                book = remote_import.import_local_file(
                    lib, tmp_path, extract_text=not no_text, extract_cover=not no_cover
                )

            if book:
                console.print(f"[green]✓ Imported: {safe(book.title)}[/green]")
                console.print(f"  ID: {book.id}")
                console.print(f"  Authors: {safe(', '.join(a.name for a in book.authors))}")
            else:
                console.print("[yellow]Import failed or book already exists[/yellow]")
        finally:
            lib.close()

    except typer.Exit:
        raise
    except remote_import.RemoteImportError as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)
    except httpx.HTTPError as e:
        console.print(f"[red]Error downloading file: {safe(e)}[/red]")
        raise typer.Exit(code=1)
    except Exception as e:
        console.print(f"[red]Error importing from URL: {safe(e)}[/red]")
        logger.exception("URL import error details:")
        raise typer.Exit(code=1)


@import_app.command(name="opds")
def import_opds(
    opds_url: str = typer.Argument(..., help="OPDS catalog URL"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    limit: Optional[int] = typer.Option(None, "--limit", "-n", help="Limit number of books to import"),
    no_text: bool = typer.Option(False, "--no-text", help="Skip text extraction"),
    no_cover: bool = typer.Option(False, "--no-cover", help="Skip cover extraction")
):
    """
    Import books from an OPDS catalog feed.

    OPDS (Open Publication Distribution System) is a standard format used by
    many digital libraries and ebook servers for distributing ebooks.

    Examples:
        book-memex import opds https://example.com/opds/catalog.xml
        book-memex import opds https://library.example.com/opds --limit 50
    """
    import httpx
    import xml.etree.ElementTree as ET
    from urllib.parse import urljoin
    from .extract_metadata import extract_metadata
    from .ident import IDENTITY_HASH_KEY
    from . import remote_import

    library_path = resolve_library_path(library_path)

    if not opds_url.startswith(('http://', 'https://')):
        console.print("[red]Error: Invalid URL. Must start with http:// or https://[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path, create=True)

        console.print(f"Fetching OPDS catalog: {safe(opds_url)}")

        with httpx.Client(follow_redirects=True, timeout=30.0) as client:
            feed = remote_import.fetch_feed(opds_url, client=client)

            # Parse the OPDS (Atom) feed; a DTD or an oversized feed is refused.
            root = remote_import.parse_feed(feed)

            # OPDS uses Atom namespace
            ns = {
                'atom': 'http://www.w3.org/2005/Atom',
                'opds': 'http://opds-spec.org/2010/catalog',
                'dc': 'http://purl.org/dc/elements/1.1/'
            }

            entries = root.findall('.//atom:entry', ns)
            if not entries:
                entries = root.findall('.//entry')

            if limit:
                entries = entries[:limit]

            console.print(f"Found {len(entries)} entries in catalog")

            if len(entries) == 0:
                console.print("[yellow]No entries found in OPDS catalog.[/yellow]")
                lib.close()
                raise typer.Exit(code=0)

            imported = 0
            failed = 0
            skipped = 0

            with Progress() as progress:
                task = progress.add_task("[cyan]Importing from OPDS...", total=len(entries))

                for entry in entries:
                    title_el = remote_import.find_child(entry, 'atom:title', 'title', ns=ns)
                    title = (title_el.text or 'Unknown') if title_el is not None else 'Unknown'
                    progress.update(task, description=f"[cyan]Importing: {safe(title[:40])}...")

                    try:
                        # Find acquisition link
                        acquisition_link = None
                        for link in entry.findall('atom:link', ns) or entry.findall('link'):
                            rel = link.get('rel', '')
                            href = link.get('href', '')
                            link_type = link.get('type', '')

                            if 'acquisition' in rel and href:
                                if 'epub' in link_type:
                                    acquisition_link = href
                                    break
                                elif 'pdf' in link_type and not acquisition_link:
                                    acquisition_link = href

                        if not acquisition_link:
                            skipped += 1
                            progress.advance(task)
                            continue

                        # Make URL absolute
                        if not acquisition_link.startswith(('http://', 'https://')):
                            acquisition_link = urljoin(opds_url, acquisition_link)

                        # Download into a private temp dir (always removed).
                        with remote_import.download_dir() as tmp_dir:
                            tmp_path = remote_import.download(
                                acquisition_link, tmp_dir, client=client, default_ext='.epub'
                            )
                            metadata = extract_metadata(str(tmp_path))
                            if title != 'Unknown' and metadata.get(IDENTITY_HASH_KEY):
                                # The file names nothing: show the feed's title,
                                # keep the content-derived id.
                                metadata['title'] = title

                            book = lib.add_book(
                                tmp_path,
                                metadata=metadata,
                                extract_text=not no_text,
                                extract_cover=not no_cover
                            )

                        if book:
                            imported += 1
                        else:
                            skipped += 1

                    except Exception as e:
                        failed += 1
                        logger.debug(f"Failed to import {title}: {e}")

                    progress.advance(task)

            # Summary
            console.print(f"\n[bold]OPDS Import Summary:[/bold]")
            console.print(f"  Imported: {imported}")
            console.print(f"  Skipped (no download link or duplicate): {skipped}")
            if failed > 0:
                console.print(f"  Failed: {failed}")

        lib.close()

    except typer.Exit:
        raise
    except httpx.HTTPError as e:
        console.print(f"[red]Error fetching OPDS feed: {safe(e)}[/red]")
        raise typer.Exit(code=1)
    except ET.ParseError as e:
        console.print(f"[red]Error parsing OPDS feed: {safe(e)}[/red]")
        raise typer.Exit(code=1)
    except Exception as e:
        console.print(f"[red]Error importing from OPDS: {safe(e)}[/red]")
        logger.exception("OPDS import error details:")
        raise typer.Exit(code=1)


@import_app.command(name="isbn")
def import_isbn(
    isbn: str = typer.Argument(..., help="ISBN-10 or ISBN-13"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)")
):
    """
    Create a book entry by ISBN lookup.

    Fetches book metadata from Google Books and Open Library APIs.
    Creates a metadata-only entry without an actual ebook file.

    Examples:
        book-memex import isbn 978-0-13-468599-1
        book-memex import isbn 0134685997 ~/my-library
    """
    import httpx
    from . import remote_import

    library_path = resolve_library_path(library_path)

    try:
        clean_isbn = remote_import.validate_isbn(isbn)
    except remote_import.RemoteImportError as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path, create=True)
        try:
            existing = remote_import.find_book_by_isbn(lib.session, clean_isbn)
            if existing is not None:
                state = " (archived)" if existing.archived_at is not None else ""
                console.print(
                    f"[yellow]Already in library{state}: [{existing.id}] {safe(existing.title)}[/yellow]"
                )
                return

            console.print(f"Looking up ISBN: {safe(clean_isbn)}")
            with httpx.Client(timeout=15.0) as client:
                metadata = remote_import.lookup_isbn(clean_isbn, client)
            if not metadata:
                console.print(f"[red]Error: No book found for ISBN: {safe(clean_isbn)}[/red]")
                raise typer.Exit(code=1)

            # Canonical isbn_<n> id, FTS row, identifier row (book-B-B27).
            book, _created = remote_import.create_book_from_isbn(lib, clean_isbn, metadata)

            console.print(f"[green]✓ Created: {safe(book.title)}[/green]")
            console.print(f"  ID: {book.id}")
            if book.authors:
                console.print(f"  Authors: {safe(', '.join(a.name for a in book.authors))}")
            if book.publisher:
                console.print(f"  Publisher: {safe(book.publisher)}")
            if book.subjects:
                console.print(f"  Subjects: {safe(', '.join(s.name for s in book.subjects[:5]))}")
            console.print(f"  [dim]Note: This is a metadata-only entry (no file attached)[/dim]")
        finally:
            lib.close()

    except typer.Exit:
        raise
    except httpx.HTTPError as e:
        console.print(f"[red]Error looking up ISBN: {safe(e)}[/red]")
        raise typer.Exit(code=1)
    except Exception as e:
        console.print(f"[red]Error importing from ISBN: {safe(e)}[/red]")
        logger.exception("ISBN import error details:")
        raise typer.Exit(code=1)


@query_app.command()
def search(
    query: str = typer.Argument(..., help="Search query"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    limit: int = typer.Option(20, "--limit", "-n", help="Maximum number of results"),
    offset: int = typer.Option(0, "--offset", help="Skip first N results (for pagination)"),
    strict: bool = typer.Option(
        False, "--strict",
        help="Report an unknown field: (exit 2) instead of searching the term as text",
    ),
):
    """
    Search books in database-backed library using full-text search.

    Searches across titles, descriptions, and extracted text content using
    SQLite's FTS5 engine for fast, relevance-ranked results.
    If no library path is specified, uses the default from config.

    An unknown `field:` (a typo such as `auther:`, a pasted URL) is searched
    as plain text, as in the web UI and OPDS. With --strict it is an error
    instead: the message lists the known fields on stderr and the command
    exits 2 (usage), so a script can tell a mistyped query from no results
    (exit 0) and from a failure (exit 1).

    Examples:
        book-memex query search "python programming"                  # Uses config default
        book-memex query search "python programming" ~/my-library
        book-memex query search "machine learning" --limit 50
        book-memex query search "python" --offset 20 --limit 20       # Page 2
        book-memex query search "author:knuth" --strict
    """
    from .search_parser import SearchSyntaxError

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)

        try:
            results = lib.search(query, limit=limit, offset=offset, strict=strict)
        except SearchSyntaxError as exc:
            lib.close()
            _print_unwrapped(exc, prefix="Search error: ")
            raise typer.Exit(code=2) from None

        # The query is the user's text: escaped, so "[...]" is not read as
        # rich markup (it raised MarkupError and turned a search into exit 1).
        shown = safe(query)
        if not results:
            if offset > 0:
                console.print(f"[yellow]No more results for: {shown}[/yellow]")
            else:
                console.print(f"[yellow]No results found for: {shown}[/yellow]")
        else:
            table = Table(title=f"Search Results: '{shown}'")
            table.add_column("ID", style="cyan")
            table.add_column("Title", style="green")
            table.add_column("Authors", style="blue")
            table.add_column("Language", style="magenta")

            for book in results:
                authors = ", ".join(a.name for a in book.authors[:2])
                if len(book.authors) > 2:
                    authors += f" +{len(book.authors) - 2} more"

                table.add_row(
                    str(book.id),
                    safe(book.title[:50]),
                    safe(authors),
                    safe(book.language or "?"),
                )

            console.print(table)

            # Display pagination info
            start = offset + 1
            end = offset + len(results)
            if len(results) < limit:
                # We got fewer than requested, so we know the total
                total = offset + len(results)
                console.print(f"\n[dim]Showing {start}-{end} of {total} results[/dim]")
            else:
                # More results may exist
                console.print(f"\n[dim]Showing {start}-{end} (more results may exist, use --offset {end} for next page)[/dim]")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error searching library: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@query_app.command()
def stats(
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)")
):
    """
    Show statistics for database-backed library.

    Displays book counts, author counts, language distribution,
    format distribution, and reading progress.
    If no library path is specified, uses the default from config.

    Example:
        book-memex query stats                # Uses config default
        book-memex query stats ~/my-library
    """

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)

        stats = lib.stats()

        table = Table(title="Library Statistics")
        table.add_column("Metric", style="cyan")
        table.add_column("Count", style="green", justify="right")

        table.add_row("Total Books", str(stats['total_books']))
        table.add_row("Total Authors", str(stats['total_authors']))
        table.add_row("Total Subjects", str(stats['total_subjects']))
        table.add_row("Total Files", str(stats['total_files']))
        table.add_row("Books Read", str(stats['read_count']))
        table.add_row("Currently Reading", str(stats['reading_count']))

        console.print(table)

        # Language distribution
        if stats['languages']:
            console.print("\n[bold]Languages:[/bold]")
            for lang, count in sorted(stats['languages'].items(), key=lambda x: x[1], reverse=True):
                console.print(f"  {safe(lang)}: {count}")

        # Format distribution
        if stats['formats']:
            console.print("\n[bold]Formats:[/bold]")
            for fmt, count in sorted(stats['formats'].items(), key=lambda x: x[1], reverse=True):
                console.print(f"  {safe(fmt)}: {count}")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error getting library stats: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@query_app.command()
def sql(
    query: str = typer.Argument(..., help="SQL query to execute (read-only: SELECT, WITH, VALUES or a read PRAGMA)"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    format: str = typer.Option("table", "--format", "-f", help="Output format: table, json, csv"),
    limit: Optional[int] = typer.Option(None, "--limit", "-n", help="Maximum rows to return (default 1000). A LIMIT in the query still applies; a warning goes to stderr when rows are cut off"),
    timeout: float = typer.Option(30.0, "--timeout", help="Stop the query after this many seconds (rows found so far are printed, with a warning on stderr)"),
):
    """
    Execute a read-only SQL query against the library database.

    The query runs through the shared bounded runner (arkiv.kit.sql, memex
    contract C12): a separate read-only connection with query_only and an
    authorizer that admits only reads, so column names such as created_at or
    updated_at are fine and no statement can write. SELECT, WITH (common
    table expressions, including RECURSIVE), VALUES and read-only PRAGMAs
    such as table_info are accepted. --limit caps the rows returned (default
    1000) and --timeout the wall-clock time; when either cuts the output
    short, a warning goes to stderr, so a redirected `--format csv > file`
    export is never cut short silently. json and csv go to stdout verbatim
    (no wrapping, no markup).

    Available tables: books, authors, subjects, files, covers, tags,
    personal_metadata, marginalia, marginalia_books, books_fts (full-text search)

    Examples:
        book-memex query sql "SELECT title, language FROM books WHERE language = 'en'"
        book-memex query sql "SELECT COUNT(*) as count FROM books" --format json
        book-memex query sql "SELECT a.name, COUNT(*) as books FROM authors a JOIN book_authors ba ON a.id = ba.author_id GROUP BY a.name ORDER BY books DESC" --limit 10
        book-memex query sql "WITH en AS (SELECT id FROM books WHERE language = 'en') SELECT COUNT(*) AS n FROM en"
        book-memex query sql "SELECT * FROM books_fts WHERE books_fts MATCH 'python'" --format csv
    """
    import io
    import math
    from arkiv.kit.sql import ReadOnlyQueryError, run_readonly

    library_path = resolve_library_path(library_path)
    db_path = library_path / 'library.db'

    if not db_path.exists():
        console.print(f"[red]Error: Database not found at {safe(db_path)}[/red]")
        raise typer.Exit(code=1)

    max_rows = 1000 if limit is None else limit
    if max_rows < 1:
        console.print("[red]Error: --limit must be at least 1[/red]")
        raise typer.Exit(code=1)
    if not (math.isfinite(timeout) and timeout > 0):
        console.print("[red]Error: --timeout must be a positive number of seconds[/red]")
        raise typer.Exit(code=1)

    # A local, trusted caller: no byte cap, the row cap is whatever --limit
    # says, and the deadline is --timeout (book-B-B12, contract C12).
    try:
        result = run_readonly(
            db_path, query, limit=max_rows, max_limit=max_rows,
            max_bytes=None, deadline_s=timeout,
        )
    except ReadOnlyQueryError as exc:
        console.print(f"[red]SQL Error: {safe(exc)}[/red]")
        raise typer.Exit(code=1)

    columns = result["columns"]
    rows = [[row[c] for c in columns] for row in result["rows"]]
    if not rows:
        console.print("[yellow]No results[/yellow]")
        return

    if format == "json":
        payload = [dict(zip(columns, row)) for row in rows]
        _emit(json.dumps(payload, indent=2, default=str, ensure_ascii=False))
    elif format == "csv":
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(columns)
        for row in rows:
            writer.writerow(["" if v is None else _csv_value(v) for v in row])
        _emit(output.getvalue(), end="")
    else:  # table format (default)
        table = Table(show_header=True, header_style="bold cyan")
        for col in columns:
            table.add_column(safe(col))
        for row in rows:
            table.add_row(*[safe(v) if v is not None else "" for v in row])
        console.print(table)

    console.print(f"\n[dim]{len(rows)} row(s) returned[/dim]")
    if result.get("truncated"):
        if result.get("reason") == "deadline":
            why = f"the {timeout:g}-second --timeout"
        else:
            why = "--limit"
        err_console.print(
            f"[yellow]Warning: output stopped at {len(rows)} row(s) ({why}); "
            f"the query has more. Raise {why.split()[-1]} to get them.[/yellow]"
        )


def _csv_value(value):
    """A CSV cell for a kit value: BLOBs arrive as ``{"$blob": n}``."""
    if isinstance(value, dict):
        return json.dumps(value)
    return value


@query_app.command(name="list")
def list_books(
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    limit: int = typer.Option(50, "--limit", "-n", help="Maximum number of books to show"),
    offset: int = typer.Option(0, "--offset", help="Starting offset"),
    author: Optional[str] = typer.Option(None, "--author", "-a", help="Filter by author"),
    subject: Optional[str] = typer.Option(None, "--subject", "-s", help="Filter by subject"),
    language: Optional[str] = typer.Option(None, "--language", "-l", help="Filter by language"),
    favorite: Optional[bool] = typer.Option(None, "--favorite", "-f", help="Filter by favorite status"),
    reading_status: Optional[str] = typer.Option(None, "--status", "-S", help="Filter by reading status (reading, completed, unread)"),
    view_name: Optional[str] = typer.Option(None, "--view", "-v", help="List books from a named view"),
    archived: bool = typer.Option(False, "--archived", help="List only archived (soft-deleted) books; restore with `book restore`"),
):
    """
    List books in database-backed library with optional filtering.

    Supports pagination and filtering by author, subject, language,
    favorite status, and reading status. Can also list books from a view.
    If no library path is specified, uses the default from config.

    Examples:
        book-memex query list                           # Uses config default
        book-memex query list ~/my-library
        book-memex query list --author "Knuth"
        book-memex query list --subject "Python" --limit 20
        book-memex list --favorite                # List favorites
        book-memex list --status reading          # Currently reading
        book-memex list --status completed        # Completed books
        book-memex list --view favorites          # List from a view
        book-memex list --view "programming"      # List from custom view
        book-memex query list --archived          # Soft-deleted books
    """

    library_path = resolve_library_path(library_path)

    if archived and view_name:
        console.print("[red]Error: --archived cannot be combined with --view (views list live books only)[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)

        # If view specified, use view service
        if view_name:
            from .views.service import ViewService
            view_svc = ViewService(lib.session)

            try:
                transformed = view_svc.evaluate(view_name)
                books = [tb.book for tb in transformed]
                total = len(books)

                # Apply pagination manually
                books = books[offset:offset + limit]

            except ValueError as e:
                console.print(f"[red]Error: {safe(e)}[/red]")
                lib.close()
                raise typer.Exit(code=1)
        else:
            # Build query with filters
            query = lib.query()
            if archived:
                # QueryBuilder hides archived rows; start from them instead
                # and keep the other filters (book-B-B16).
                from .db.models import Book as _Book
                query._query = lib.session.query(_Book).filter(_Book.archived_at.isnot(None))

            if author:
                query = query.filter_by_author(author)
            if subject:
                query = query.filter_by_subject(subject)
            if language:
                query = query.filter_by_language(language)
            if favorite is not None:
                query = query.filter_by_favorite(favorite)
            if reading_status:
                # Map 'completed' to 'read' for DB compatibility
                status = 'read' if reading_status == 'completed' else reading_status
                query = query.filter_by_reading_status(status)

            # Get total count before applying limit/offset
            total = query.count()

            query = query.order_by('title').limit(limit).offset(offset)
            books = preload_books(lib.session, query.all())

        if not books:
            console.print("[yellow]No archived books[/yellow]" if archived else "[yellow]No books found[/yellow]")
        else:
            table = Table(title="Archived books" if archived else "Books")
            table.add_column("ID", style="cyan")
            table.add_column("Title", style="green")
            table.add_column("Authors", style="blue")
            table.add_column("Language", style="magenta")
            table.add_column("Formats", style="yellow")

            for book in books:
                authors = ", ".join(a.name for a in book.authors[:2])
                if len(book.authors) > 2:
                    authors += f" +{len(book.authors) - 2}"

                formats = ", ".join(f.format for f in book.files)

                table.add_row(
                    str(book.id),
                    safe(book.title[:40]),
                    safe(authors[:30]),
                    safe(book.language or "?"),
                    safe(formats),
                )

            console.print(table)

            # Display pagination info
            start = offset + 1
            end = offset + len(books)
            console.print(f"\n[dim]Showing {start}-{end} of {total} books[/dim]")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error listing books: {safe(e)}[/red]")
        raise typer.Exit(code=1)


# ============================================================================
# Book Commands - Book-specific operations
# ============================================================================

@book_app.command(name="info")
def book_info(
    book_id: int = typer.Argument(..., help="Book ID"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    format: str = typer.Option("table", "--format", "-f", help="Output format: table, json"),
):
    """
    Show detailed information about a book.

    Examples:
        book-memex book info 42
        book-memex book info 42 --format json
    """

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        book = lib.get_book(book_id)

        if not book:
            console.print(f"[yellow]Book {book_id} not found[/yellow]")
            lib.close()
            raise typer.Exit(code=1)

        if format == "json":
            data = {
                "id": book.id,
                "title": book.title,
                "authors": [a.name for a in book.authors],
                "subjects": [s.name for s in book.subjects],
                "language": book.language,
                "publisher": book.publisher,
                "publication_date": book.publication_date,
                "series": book.series,
                "series_index": book.series_index,
                "description": book.description,
                "files": [{"format": f.format, "size": f.size_bytes, "path": f.path} for f in book.files],
                "tags": [t.path for t in book.tags],
            }
            if book.personal:
                pm = book.personal
                data["personal"] = {
                    "rating": pm.rating,
                    "favorite": pm.favorite,
                    "reading_status": pm.reading_status,
                    "progress": pm.reading_progress,
                    "personal_tags": pm.personal_tags,
                }
            _emit(json.dumps(data, indent=2, default=str))
        else:
            table = Table(title=f"Book #{book.id}", show_header=False)
            table.add_column("Field", style="cyan")
            table.add_column("Value")

            table.add_row("Title", safe(book.title or ""))
            table.add_row("Authors", safe(", ".join(a.name for a in book.authors)))
            table.add_row("Language", safe(book.language or ""))
            table.add_row("Subjects", safe(", ".join(s.name for s in book.subjects)))
            table.add_row("Publisher", safe(book.publisher or ""))
            table.add_row("Published", safe(book.publication_date or ""))
            if book.series:
                series_info = book.series
                if book.series_index:
                    series_info += f" #{book.series_index}"
                table.add_row("Series", safe(series_info))
            table.add_row("Tags", safe(", ".join(t.path for t in book.tags)))

            if book.files:
                files_str = ", ".join(f"{f.format} ({f.size_bytes or 0:,} bytes)" for f in book.files)
                table.add_row("Files", safe(files_str))

            if book.personal:
                pm = book.personal
                table.add_row("Rating", f"{pm.rating}/5" if pm.rating else "Not rated")
                table.add_row("Favorite", "Yes" if pm.favorite else "No")
                table.add_row("Status", safe(pm.reading_status or "unread"))
                if pm.reading_progress:
                    table.add_row("Progress", f"{pm.reading_progress}%")

            console.print(table)

            if book.description:
                console.print("\n[bold]Description:[/bold]")
                desc = book.description[:500] + ("..." if len(book.description) > 500 else "")
                console.print(safe(desc, multiline=True))

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error getting book info: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@book_app.command(name="status")
def book_status(
    book_id: int = typer.Argument(..., help="Book ID"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    status: Optional[str] = typer.Option(None, "--set", "-s", help="Set reading status: unread, reading, completed"),
):
    """
    Get or set the reading status of a book.

    Examples:
        book-memex book status 42                    # Show current status
        book-memex book status 42 --set reading      # Mark as currently reading
        book-memex book status 42 --set completed    # Mark as completed
    """

    library_path = resolve_library_path(library_path)

    valid_statuses = ["unread", "reading", "completed"]

    if status and status not in valid_statuses:
        console.print(f"[red]Error: Invalid status. Must be one of: {', '.join(valid_statuses)}[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)
        book = lib.get_book(book_id)

        if not book:
            console.print(f"[yellow]Book {book_id} not found[/yellow]")
            lib.close()
            raise typer.Exit(code=1)

        if status:
            lib.update_reading_status(book_id, status)
            console.print(f"[green]✓ Set status of '{safe(book.title)}' to: {safe(status)}[/green]")
        else:
            current = book.personal.reading_status if book.personal else "unread"
            console.print(f"[cyan]{safe(book.title)}[/cyan]: {safe(current)}")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error updating status: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@book_app.command(name="progress")
def book_progress(
    book_id: int = typer.Argument(..., help="Book ID"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    progress: Optional[int] = typer.Option(None, "--set", "-s", help="Set progress percentage (0-100)"),
):
    """
    Get or set the reading progress of a book.

    Examples:
        book-memex book progress 42                # Show current progress
        book-memex book progress 42 --set 50       # Set to 50%
    """

    library_path = resolve_library_path(library_path)

    if progress is not None and not (0 <= progress <= 100):
        console.print(f"[red]Error: Progress must be between 0 and 100[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)
        book = lib.get_book(book_id)

        if not book:
            console.print(f"[yellow]Book {book_id} not found[/yellow]")
            lib.close()
            raise typer.Exit(code=1)

        if progress is not None:
            # Use update_reading_status with progress parameter (keeps current status)
            current_status = book.personal.reading_status if book.personal else "reading"
            lib.update_reading_status(book_id, current_status, progress=progress)
            console.print(f"[green]✓ Set progress of '{safe(book.title)}' to: {progress}%[/green]")
        else:
            current = book.personal.reading_progress if book.personal and book.personal.reading_progress else 0
            console.print(f"[cyan]{safe(book.title)}[/cyan]: {safe(current)}%")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error updating progress: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@book_app.command(name="open")
def book_open(
    book_id: int = typer.Argument(..., help="Book ID"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    format: Optional[str] = typer.Option(None, "--format", "-f", help="Preferred format (pdf, epub, etc.)"),
):
    """
    Open a book file in the default application (alias of `book read`).

    Examples:
        book-memex book open 42                # Open first available file
        book-memex book open 42 --format pdf   # Open PDF version
    """
    # This used to be a second copy of `book read` that built
    # <lib>/files/files/... paths and always failed (book-B-B7).
    read_book(book_id, library_path, text=False, page=None, format_choice=format)


@book_app.command(name="rate")
def book_rate(
    book_id: int = typer.Argument(..., help="Book ID"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    rating: float = typer.Option(..., "--rating", "-r", help="Rating (0-5 stars)")
):
    """
    Rate a book (0-5 stars).

    Example:
        book-memex book rate 42 --rating 4.5
        book-memex book rate 42 ~/my-library --rating 4.5
    """

    library_path = resolve_library_path(library_path)

    if not (0 <= rating <= 5):
        console.print(f"[red]Error: Rating must be between 0 and 5[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)
        lib.update_reading_status(book_id, "unread", rating=rating)

        book = lib.get_book(book_id)
        if book:
            console.print(f"[green]✓ Rated '{safe(book.title)}': {rating} stars[/green]")
        else:
            console.print(f"[yellow]Book {book_id} not found[/yellow]")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error rating book: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@book_app.command(name="favorite")
def book_favorite(
    book_id: int = typer.Argument(..., help="Book ID"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    unfavorite: bool = typer.Option(False, "--unfavorite", "-u", help="Remove from favorites")
):
    """
    Mark/unmark a book as favorite.

    Examples:
        book-memex book favorite 42
        book-memex book favorite 42 --unfavorite
    """

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        lib.set_favorite(book_id, favorite=not unfavorite)

        book = lib.get_book(book_id)
        if book:
            action = "Removed from" if unfavorite else "Added to"
            console.print(f"[green]✓ {action} favorites: '{safe(book.title)}'[/green]")
        else:
            console.print(f"[yellow]Book {book_id} not found[/yellow]")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error updating favorite: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@book_app.command(name="tag")
def book_tag(
    book_id: int = typer.Argument(..., help="Book ID"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    tags: str = typer.Option(..., "--tags", "-t", help="Tags (comma-separated)"),
    remove: bool = typer.Option(False, "--remove", "-r", help="Remove tags instead of adding")
):
    """
    Add or remove personal tags from a specific book.

    Use 'book-memex tag' for database-wide hierarchical tag management.

    Examples:
        book-memex book tag 42 --tags "to-read,programming"
        book-memex book tag 42 --tags "to-read" --remove
    """

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        tag_list = [t.strip() for t in tags.split(',')]

        if remove:
            lib.remove_tags(book_id, tag_list)
            action = "Removed tags from"
        else:
            lib.add_tags(book_id, tag_list)
            action = "Added tags to"

        book = lib.get_book(book_id)
        if book:
            console.print(f"[green]✓ {action} '{safe(book.title)}': {safe(', '.join(tag_list))}[/green]")
        else:
            console.print(f"[yellow]Book {book_id} not found[/yellow]")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error updating tags: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@book_app.command(name="delete")
def book_delete(
    book_id: int = typer.Argument(..., help="Book ID to delete"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    hard: bool = typer.Option(False, "--hard", help="Physically delete the row (default is a soft delete / archive)"),
    delete_files: bool = typer.Option(False, "--delete-files", "-f", help="Also delete files from disk (implies --hard)"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt"),
):
    """
    Delete a book from the library.

    Soft delete by default (sets archived_at): the book is hidden from
    default queries but its reading sessions, ratings/progress, identifiers,
    and marginalia survive, and its URI keeps resolving. Use --hard to
    physically remove the row (cascading those children). --delete-files
    implies --hard and also unlinks files from disk.

    Examples:
        book-memex book delete 42                    # Soft delete (archive)
        book-memex book delete 42 --hard             # Physical delete
        book-memex book delete 42 --delete-files     # Physical delete + files
        book-memex book delete 42 -y                 # Skip confirmation
    """

    library_path = resolve_library_path(library_path)

    # Deleting files only makes sense for a physical delete.
    if delete_files:
        hard = True

    try:
        lib = open_library(library_path)
        # A hard delete must reach archived books too; otherwise an archived
        # book could never be purged from the CLI (book-B-B16).
        book = lib.get_book(book_id, include_archived=hard)

        if not book:
            hint = " (archived books need --hard)" if lib.get_book(book_id, include_archived=True) else ""
            console.print(f"[yellow]Book {book_id} not found{hint}[/yellow]")
            lib.close()
            raise typer.Exit(code=1)

        # Show book info before deletion
        mode = "permanently delete" if hard else "archive (soft delete)"
        console.print(f"[cyan]Book to {mode}:[/cyan]")
        console.print(f"  ID: {book.id}")
        console.print(f"  Title: {safe(book.title)}")
        console.print(f"  Authors: {safe(', '.join(a.name for a in book.authors))}")
        if book.files:
            console.print(f"  Files: {len(book.files)}")

        if delete_files:
            console.print(f"[yellow]  ⚠ Files will also be deleted from disk[/yellow]")
        elif hard:
            console.print("[yellow]  ⚠ Reading history, ratings, and identifiers will be destroyed[/yellow]")

        # Confirm deletion
        if not yes:
            if not Confirm.ask(f"\n{mode.capitalize()} this book?"):
                console.print("[dim]Cancelled[/dim]")
                lib.close()
                return

        title = book.title
        lib.delete_book(book_id, hard=hard, delete_files=delete_files)
        verb = "Deleted" if hard else "Archived"
        console.print(f"[green]✓ {verb} book: {safe(title)}[/green]")
        if not hard:
            # A literal placeholder, not the id (closure D13).
            console.print(
                f"[dim]Undo with `book-memex book restore <id>` (this book's id is {int(book_id)}).[/dim]",
                soft_wrap=True,
            )

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error deleting book: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@book_app.command(name="restore")
def book_restore(
    book_id: int = typer.Argument(..., help="ID of an archived (soft-deleted) book"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
):
    """
    Restore a soft-deleted (archived) book.

    Clears archived_at, so the book reappears in listings, search, views
    and exports with its reading history, notes and files intact.
    List archived books with `book-memex query list --archived`.

    Example:
        book-memex book restore 42
    """
    from .core.soft_delete import restore as _restore_row

    library_path = resolve_library_path(library_path)
    try:
        lib = open_library(library_path)
        try:
            book = lib.get_book(book_id, include_archived=True)
            if book is None:
                console.print(f"[yellow]Book {book_id} not found[/yellow]")
                raise typer.Exit(code=1)
            if book.archived_at is None:
                console.print(f"[yellow]Book {book_id} is not archived[/yellow]")
                return
            _restore_row(lib.session, book)
            lib.session.commit()
            console.print(f"[green]✓ Restored book: {safe(book.title)}[/green]")
        finally:
            lib.close()
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error restoring book: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@book_app.command(name="edit")
def book_edit(
    book_id: int = typer.Argument(..., help="Book ID to edit"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    title: Optional[str] = typer.Option(None, "--title", "-t", help="New title"),
    authors: Optional[str] = typer.Option(None, "--authors", "-a", help="New authors (comma-separated, replaces existing)"),
    language: Optional[str] = typer.Option(None, "--language", "-l", help="New language code"),
    publisher: Optional[str] = typer.Option(None, "--publisher", "-p", help="New publisher"),
    series: Optional[str] = typer.Option(None, "--series", "-s", help="Series name"),
    series_index: Optional[float] = typer.Option(None, "--series-index", help="Series index/number"),
    description: Optional[str] = typer.Option(None, "--description", "-d", help="New description"),
    add_subject: Optional[str] = typer.Option(None, "--add-subject", help="Add a subject/category"),
    remove_subject: Optional[str] = typer.Option(None, "--remove-subject", help="Remove a subject/category"),
):
    """
    Edit book metadata.

    Only specified fields are updated; others remain unchanged.

    Examples:
        book-memex book edit 42 --title "New Title"
        book-memex book edit 42 --authors "John Doe, Jane Smith"
        book-memex book edit 42 --series "My Series" --series-index 3
        book-memex book edit 42 --add-subject "Programming"
    """
    from .db.models import Author, Subject

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        book = lib.get_book(book_id)

        if not book:
            console.print(f"[yellow]Book {book_id} not found[/yellow]")
            lib.close()
            raise typer.Exit(code=1)

        changes = []

        # Update simple fields
        if title is not None:
            book.title = title
            changes.append(f"title → '{title}'")

        if language is not None:
            book.language = language
            changes.append(f"language → '{language}'")

        if publisher is not None:
            book.publisher = publisher
            changes.append(f"publisher → '{publisher}'")

        if series is not None:
            book.series = series
            changes.append(f"series → '{series}'")

        if series_index is not None:
            book.series_index = series_index
            changes.append(f"series_index → {series_index}")

        if description is not None:
            book.description = description
            changes.append(f"description updated")

        # Update authors (replaces all)
        if authors is not None:
            author_names = [a.strip() for a in authors.split(',')]
            book.authors.clear()
            for name in author_names:
                author = lib.session.query(Author).filter_by(name=name).first()
                if not author:
                    author = Author(name=name)
                    lib.session.add(author)
                book.authors.append(author)
            changes.append(f"authors → {author_names}")

        # Add subject
        if add_subject:
            lib.add_subject(book_id, add_subject)
            changes.append(f"added subject '{add_subject}'")

        # Remove subject
        if remove_subject:
            subject = lib.session.query(Subject).filter_by(name=remove_subject).first()
            if subject and subject in book.subjects:
                book.subjects.remove(subject)
                changes.append(f"removed subject '{remove_subject}'")

        if not changes:
            console.print("[yellow]No changes specified[/yellow]")
            lib.close()
            return

        # Keep books_fts (not trigger-maintained) in sync when a searchable
        # field changed, so `book search` reflects the edit (BM-5).
        if title is not None or description is not None:
            from .services.text_extraction import reindex_book_metadata
            reindex_book_metadata(lib.session, book_id)

        lib.session.commit()
        console.print(f"[green]✓ Updated '{safe(book.title)}':[/green]")
        for change in changes:
            console.print(f"  • {safe(change)}")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error editing book: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@book_app.command(name="merge")
def book_merge(
    primary_id: int = typer.Argument(..., help="Book ID to keep (receives merged data)"),
    secondary_ids: str = typer.Argument(..., help="Book IDs to merge into primary (comma-separated)"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    delete_duplicate_files: bool = typer.Option(False, "--delete-duplicates", help="Delete duplicate files from disk"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be merged without making changes"),
):
    """
    Merge multiple books into one.

    The primary book receives metadata and files from secondary books.
    Secondary books are deleted after merging.

    Merge strategy:
    - Scalar fields: Keep primary's value, use secondary's if primary is empty
    - Authors/subjects/tags: Combined from all books
    - Files: All files moved to primary (duplicates by hash are skipped)
    - Personal metadata: Keep higher rating, more advanced reading status

    Examples:
        book-memex book merge 42 43         # Merge book 43 into book 42
        book-memex book merge 42 43,44,45   # Merge multiple books into 42
        book-memex book merge 42 43 --dry-run  # Preview merge without changes
    """
    from rich.table import Table

    library_path = resolve_library_path(library_path)

    # Parse secondary IDs
    try:
        sec_ids = [int(x.strip()) for x in secondary_ids.split(",") if x.strip()]
    except ValueError:
        console.print("[red]Error: Secondary IDs must be comma-separated integers[/red]")
        raise typer.Exit(code=1)

    if not sec_ids:
        console.print("[red]Error: No secondary book IDs provided[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)

        # Get primary book
        primary = lib.get_book(primary_id)
        if not primary:
            console.print(f"[red]Error: Primary book {primary_id} not found[/red]")
            lib.close()
            raise typer.Exit(code=1)

        # Get secondary books
        secondaries = []
        for sid in sec_ids:
            if sid == primary_id:
                console.print(f"[yellow]Warning: Skipping {sid} (same as primary)[/yellow]")
                continue
            book = lib.get_book(sid)
            if book:
                secondaries.append(book)
            else:
                console.print(f"[yellow]Warning: Book {sid} not found, skipping[/yellow]")

        if not secondaries:
            console.print("[yellow]No valid secondary books to merge[/yellow]")
            lib.close()
            raise typer.Exit(code=1)

        # Show merge preview
        console.print(f"\n[bold cyan]Merge Preview[/bold cyan]\n")
        console.print(f"[green]Primary book (will keep):[/green]")
        console.print(f"  ID: {primary.id}")
        console.print(f"  Title: {safe(primary.title)}")
        console.print(f"  Authors: {safe(', '.join(a.name for a in primary.authors))}")
        console.print(f"  Files: {len(primary.files)}")

        console.print(f"\n[yellow]Books to merge (will be deleted):[/yellow]")
        table = Table(show_header=True, header_style="bold")
        table.add_column("ID", style="dim")
        table.add_column("Title")
        table.add_column("Authors")
        table.add_column("Files")

        total_files = len(primary.files)
        for book in secondaries:
            authors = ", ".join(a.name for a in book.authors[:2])
            if len(book.authors) > 2:
                authors += "..."
            table.add_row(
                str(book.id),
                safe(book.title[:50] + ("..." if len(book.title) > 50 else "")),
                safe(authors),
                str(len(book.files))
            )
            total_files += len(book.files)

        console.print(table)
        console.print(f"\n[dim]After merge: Primary will have up to {total_files} files[/dim]")

        if dry_run:
            console.print("\n[yellow]Dry run - no changes made[/yellow]")
            lib.close()
            return

        # Confirm
        if not yes:
            from rich.prompt import Confirm
            if not Confirm.ask(f"\nMerge {len(secondaries)} book(s) into '{safe(primary.title)}'?"):
                console.print("[dim]Cancelled[/dim]")
                lib.close()
                return

        # Perform merge
        merged, deleted_ids = lib.merge_books(
            primary_id,
            [b.id for b in secondaries],
            delete_secondary_files=delete_duplicate_files
        )

        if merged:
            console.print(f"\n[green]✓ Merged {len(deleted_ids)} book(s) into '{safe(merged.title)}'[/green]")
            console.print(f"  Files: {len(merged.files)}")
            console.print(f"  Authors: {safe(', '.join(a.name for a in merged.authors))}")
            if merged.subjects:
                console.print(f"  Subjects: {safe(', '.join(s.name for s in merged.subjects[:5]))}")
        else:
            console.print("[red]Merge failed[/red]")
            raise typer.Exit(code=1)

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error merging books: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@book_app.command(name="bulk-edit")
def book_bulk_edit(
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    ids: Optional[str] = typer.Option(None, "--ids", "-i", help="Comma-separated book IDs"),
    search: Optional[str] = typer.Option(None, "--search", "-s", help="Search query to select books"),
    view_name: Optional[str] = typer.Option(None, "--view", "-v", help="View name to select books from"),
    # Edit options
    language: Optional[str] = typer.Option(None, "--language", "-l", help="Set language for all selected books"),
    publisher: Optional[str] = typer.Option(None, "--publisher", "-p", help="Set publisher for all selected books"),
    series: Optional[str] = typer.Option(None, "--series", help="Set series name"),
    add_tag: Optional[str] = typer.Option(None, "--add-tag", help="Add a tag to all selected books"),
    remove_tag: Optional[str] = typer.Option(None, "--remove-tag", help="Remove a tag from all selected books"),
    add_subject: Optional[str] = typer.Option(None, "--add-subject", help="Add a subject to all selected books"),
    rating: Optional[float] = typer.Option(None, "--rating", "-r", help="Set rating (0-5) for all selected books"),
    status: Optional[str] = typer.Option(None, "--status", help="Set reading status (unread, reading, read, abandoned)"),
    favorite: Optional[bool] = typer.Option(None, "--favorite/--no-favorite", help="Set favorite status"),
    # Control options
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be changed without making changes"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
):
    """
    Bulk edit multiple books at once.

    Select books using --ids, --search, or --view, then apply changes.

    Examples:
        book-memex book bulk-edit --ids 1,2,3 --language en
        book-memex book bulk-edit --search "python" --add-tag "Programming"
        book-memex book bulk-edit --view favorites --rating 5
        book-memex book bulk-edit --search "author:Knuth" --add-subject "Computer Science"
    """
    from rich.table import Table

    library_path = resolve_library_path(library_path)

    # Must have at least one selection criteria
    if not ids and not search and not view_name:
        console.print("[red]Error: Must specify --ids, --search, or --view to select books[/red]")
        raise typer.Exit(code=1)

    # Must have at least one edit option
    has_edit = any([
        language, publisher, series, add_tag, remove_tag,
        add_subject, rating is not None, status, favorite is not None
    ])
    if not has_edit:
        console.print("[red]Error: Must specify at least one edit option[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)

        # Get selected books
        selected_books = []

        if ids:
            # Parse IDs
            try:
                book_ids = [int(x.strip()) for x in ids.split(",") if x.strip()]
            except ValueError:
                console.print("[red]Error: IDs must be comma-separated integers[/red]")
                lib.close()
                raise typer.Exit(code=1)

            for book_id in book_ids:
                book = lib.get_book(book_id)
                if book:
                    selected_books.append(book)
                else:
                    console.print(f"[yellow]Warning: Book {book_id} not found[/yellow]")

        elif search:
            # Search for books
            results = lib.search(search)
            selected_books = results

        elif view_name:
            # Get books from view
            # ViewService takes only a session and has no evaluate_view
            # (the old call raised TypeError, so --view never worked).
            from .views.service import ViewService
            try:
                selected_books = ViewService(lib.session).books(view_name)
            except ValueError as e:
                console.print(f"[red]Error: {safe(e)}[/red]")
                lib.close()
                raise typer.Exit(code=1)

        if not selected_books:
            console.print("[yellow]No books selected[/yellow]")
            lib.close()
            return

        # Show preview
        console.print(f"\n[bold cyan]Bulk Edit Preview[/bold cyan]")
        console.print(f"\n[dim]Selected {len(selected_books)} book(s)[/dim]\n")

        # Show first 10 books
        table = Table(show_header=True, header_style="bold")
        table.add_column("ID", style="dim")
        table.add_column("Title")

        for book in selected_books[:10]:
            table.add_row(str(book.id), safe(book.title[:50] + ("..." if len(book.title) > 50 else "")))

        if len(selected_books) > 10:
            table.add_row("...", f"and {len(selected_books) - 10} more")

        console.print(table)

        # Show changes
        console.print("\n[bold]Changes to apply:[/bold]")
        if language:
            console.print(f"  • Language: {safe(language)}")
        if publisher:
            console.print(f"  • Publisher: {safe(publisher)}")
        if series:
            console.print(f"  • Series: {safe(series)}")
        if add_tag:
            console.print(f"  • Add tag: {safe(add_tag)}")
        if remove_tag:
            console.print(f"  • Remove tag: {safe(remove_tag)}")
        if add_subject:
            console.print(f"  • Add subject: {safe(add_subject)}")
        if rating is not None:
            console.print(f"  • Rating: {rating}")
        if status:
            console.print(f"  • Reading status: {safe(status)}")
        if favorite is not None:
            console.print(f"  • Favorite: {favorite}")

        if dry_run:
            console.print("\n[yellow]Dry run - no changes made[/yellow]")
            lib.close()
            return

        # Confirm
        if not yes:
            from rich.prompt import Confirm
            if not Confirm.ask(f"\nApply changes to {len(selected_books)} book(s)?"):
                console.print("[dim]Cancelled[/dim]")
                lib.close()
                return

        # Apply changes
        from .db.models import Subject, Tag, PersonalMetadata

        changed = 0
        for book in selected_books:
            if language:
                book.language = language
            if publisher:
                book.publisher = publisher
            if series:
                book.series = series

            if add_subject:
                # Find or create subject
                subject = lib.session.query(Subject).filter_by(name=add_subject).first()
                if not subject:
                    subject = Subject(name=add_subject)
                    lib.session.add(subject)
                if subject not in book.subjects:
                    book.subjects.append(subject)

            if add_tag:
                # Find or create tag
                tag = lib.session.query(Tag).filter_by(path=add_tag).first()
                if not tag:
                    # Create tag with path
                    tag = Tag(name=add_tag.split("/")[-1], path=add_tag)
                    lib.session.add(tag)
                if tag not in book.tags:
                    book.tags.append(tag)

            if remove_tag:
                tag = lib.session.query(Tag).filter_by(path=remove_tag).first()
                if tag and tag in book.tags:
                    book.tags.remove(tag)

            # Personal metadata changes
            if rating is not None or status or favorite is not None:
                if not book.personal:
                    book.personal = PersonalMetadata(book_id=book.id)
                    lib.session.add(book.personal)

                if rating is not None:
                    book.personal.rating = rating
                if status:
                    book.personal.reading_status = status
                if favorite is not None:
                    book.personal.favorite = favorite

            changed += 1

        lib.session.commit()
        console.print(f"\n[green]✓ Updated {changed} book(s)[/green]")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error in bulk edit: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@book_app.command(name="similar")
def book_similar(
    book_id: int = typer.Argument(..., help="Book ID to find similar books for"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    limit: int = typer.Option(10, "--limit", "-n", help="Number of similar books to show"),
    format: str = typer.Option("table", "--format", "-f", help="Output format: table, json"),
    mode: str = typer.Option("auto", "--mode", "-m", help="Similarity mode: auto, balanced, metadata, sparse"),
):
    """
    Find books similar to a given book.

    Uses text similarity, subject overlap, and author matching to find
    related books in your library.

    Modes:
    - auto: Automatically choose based on available data (default)
    - balanced: Use content + metadata (requires extracted text)
    - metadata: Use only metadata (authors, subjects, etc.)
    - sparse: Optimized for books with limited data

    Examples:
        book-memex book similar 42
        book-memex book similar 42 --limit 20
        book-memex book similar 42 --mode metadata
    """
    from .similarity import BookSimilarity

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        book = lib.get_book(book_id)

        if not book:
            console.print(f"[yellow]Book {book_id} not found[/yellow]")
            lib.close()
            raise typer.Exit(code=1)

        # Configure similarity based on mode
        similarity_config = None
        mode_name = mode
        if mode != "auto":
            if mode == "balanced":
                similarity_config = BookSimilarity().balanced()
            elif mode == "metadata":
                similarity_config = BookSimilarity().metadata_only()
            elif mode == "sparse":
                similarity_config = BookSimilarity().sparse_friendly()
            else:
                console.print(f"[yellow]Unknown mode '{safe(mode)}', using auto[/yellow]")
                mode_name = "auto"

        similar = lib.find_similar(book_id, top_k=limit, similarity_config=similarity_config)

        if not similar:
            console.print(f"[yellow]No similar books found for '{safe(book.title)}'[/yellow]")
            lib.close()
            return

        if format == "json":
            result = [
                {
                    "id": b.id,
                    "title": b.title,
                    "authors": [a.name for a in b.authors],
                    "similarity": round(score, 3)
                }
                for b, score in similar
            ]
            _emit(json.dumps(result, indent=2))
        else:
            console.print(f"\n[bold]Books similar to '{safe(book.title)}':[/bold]\n")

            table = Table(show_header=True, header_style="bold cyan")
            table.add_column("ID", style="dim")
            table.add_column("Title")
            table.add_column("Authors")
            table.add_column("Score", justify="right")

            for sim_book, score in similar:
                authors = ", ".join(a.name for a in sim_book.authors[:2])
                if len(sim_book.authors) > 2:
                    authors += "..."
                table.add_row(
                    str(sim_book.id),
                    safe(sim_book.title[:50] + ("..." if len(sim_book.title) > 50 else "")),
                    safe(authors),
                    f"{score:.2f}"
                )

            console.print(table)

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error finding similar books: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@book_app.command(name="export")
def book_export(
    book_id: int = typer.Argument(..., help="Book ID to export"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    output: Optional[Path] = typer.Option(None, "--output", "-o", help="Output file or directory"),
    format: str = typer.Option("json", "--format", "-f", help="Export format: json, bibtex, opds, files"),
    include_files: bool = typer.Option(False, "--include-files", help="Copy book files to output directory"),
):
    """
    Export a single book's metadata or files.

    Formats:
      json   - Full metadata as JSON
      bibtex - BibTeX citation format
      opds   - OPDS Atom entry
      files  - Copy book files only (requires --output directory)

    Examples:
        book-memex book export 42                          # Print JSON to stdout
        book-memex book export 42 -f bibtex                # Print BibTeX citation
        book-memex book export 42 -o book.json             # Save JSON to file
        book-memex book export 42 -f files -o ./exports/   # Copy files to directory
        book-memex book export 42 -o ./exports/ --include-files  # JSON + files
    """
    import shutil

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        book = lib.get_book(book_id)

        if not book:
            console.print(f"[red]Book {book_id} not found[/red]")
            lib.close()
            raise typer.Exit(code=1)

        if format == "json":
            data = {
                "id": book.id,
                "title": book.title,
                "authors": [a.name for a in book.authors],
                "subjects": [s.name for s in book.subjects],
                "language": book.language,
                "publisher": book.publisher,
                "publication_date": str(book.publication_date) if book.publication_date else None,
                "series": book.series,
                "series_index": book.series_index,
                "description": book.description,
                "unique_id": book.unique_id,
                "tags": [t.path for t in book.tags],
                "files": [{"format": f.format, "size": f.size_bytes, "path": f.path} for f in book.files],
            }
            if book.personal:
                pm = book.personal
                data["personal"] = {
                    "rating": pm.rating,
                    "favorite": pm.favorite,
                    "reading_status": pm.reading_status,
                    "reading_progress": pm.reading_progress,
                }

            result = json.dumps(data, indent=2, default=str, ensure_ascii=False)

            if output:
                output.write_text(result)
                console.print(f"[green]✓ Exported to {safe(output)}[/green]")
            else:
                _emit(result)

        elif format == "bibtex":
            # Generate BibTeX entry
            authors = " and ".join(a.name for a in book.authors)
            year = str(book.publication_date)[:4] if book.publication_date else ""
            key = f"book{book.id}"

            # Create a clean key from author surname and year
            if book.authors:
                surname = book.authors[0].name.split()[-1].lower()
                surname = ''.join(c for c in surname if c.isalnum())
                key = f"{surname}{year}"

            bibtex = f"""@book{{{key},
  title = {{{book.title or ''}}},
  author = {{{authors}}},
  year = {{{year}}},
  publisher = {{{book.publisher or ''}}},
  language = {{{book.language or ''}}}
}}"""

            if output:
                output.write_text(bibtex)
                console.print(f"[green]✓ Exported BibTeX to {safe(output)}[/green]")
            else:
                _emit(bibtex)

        elif format == "opds":
            from .exports.opds_export import build_entry
            entry = build_entry(book, base_url="file://", files_dir="files", covers_dir="covers")

            if output:
                output.write_text(entry)
                console.print(f"[green]✓ Exported OPDS entry to {safe(output)}[/green]")
            else:
                _emit(entry)

        elif format == "files":
            if not output:
                console.print("[red]Error: --output directory required for 'files' format[/red]")
                lib.close()
                raise typer.Exit(code=1)

            output.mkdir(parents=True, exist_ok=True)

            if not book.files:
                console.print(f"[yellow]No files attached to book '{safe(book.title)}'[/yellow]")
            else:
                for f in book.files:
                    src = library_path / f.path
                    if src.exists():
                        dst = output / src.name
                        shutil.copy2(src, dst)
                        console.print(f"[green]✓ Copied {safe(src.name)}[/green]")
                    else:
                        console.print(f"[yellow]File not found: {safe(f.path)}[/yellow]")

        else:
            console.print(f"[red]Unknown format: {safe(format)}[/red]")
            lib.close()
            raise typer.Exit(code=1)

        # Copy files if requested (for non-files formats)
        if include_files and format != "files" and output:
            files_dir = output.parent if output.is_file() else output
            files_dir = files_dir / "files"
            files_dir.mkdir(parents=True, exist_ok=True)

            for f in book.files:
                src = library_path / f.path
                if src.exists():
                    dst = files_dir / src.name
                    shutil.copy2(src, dst)
                    console.print(f"[dim]Copied {safe(src.name)}[/dim]")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error exporting book: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@book_app.command()
def purge(
    library_path: Path = typer.Argument(..., help="Path to library"),
    # Filtering criteria
    no_files: bool = typer.Option(False, "--no-files", help="Purge books with no file attachments"),
    no_supported_formats: bool = typer.Option(False, "--no-supported-formats", help="Purge books without supported ebook formats (pdf, epub, mobi, azw3)"),
    language: Optional[str] = typer.Option(None, "--language", help="Purge books in this language"),
    format_filter: Optional[str] = typer.Option(None, "--format", help="Purge books with this format only"),
    unread: bool = typer.Option(False, "--unread", help="Purge books whose reading status is 'unread'"),
    max_rating: Optional[int] = typer.Option(None, "--max-rating", help="Purge rated books with rating <= this (1-5)"),
    author: Optional[str] = typer.Option(None, "--author", help="Purge books by this author (partial match)"),
    subject: Optional[str] = typer.Option(None, "--subject", help="Purge books with this subject (partial match)"),
    # Safety options
    dry_run: bool = typer.Option(True, "--dry-run/--execute", help="Show what would be deleted without deleting"),
    hard: bool = typer.Option(False, "--hard", help="Permanently delete the rows (and their reading history) instead of archiving them"),
    delete_files: bool = typer.Option(False, "--delete-files", help="With --hard, also delete the books' files and covers from disk"),
):
    """
    Remove books from the library that match filtering criteria.

    At least one criterion is required. By default this is a dry run.
    --execute archives the matching books (soft delete: hidden from
    listings and exports, restorable with `book restore`). Add --hard to
    delete the rows permanently, and --hard --delete-files to remove
    their files too.

    Examples:
        # Preview books without files
        book-memex book purge ~/my-library --no-files

        # Archive books without supported ebook formats
        book-memex book purge ~/my-library --no-supported-formats --execute

        # Permanently delete unread books rated 2 or lower, with their files
        book-memex book purge ~/my-library --unread --max-rating 2 --execute --hard --delete-files

        # Archive all books in a specific language
        book-memex book purge ~/my-library --language fr --execute
    """
    from rich.table import Table

    library_path = library_path.expanduser()
    criteria = [
        no_files, no_supported_formats, language, format_filter, unread,
        max_rating is not None, author, subject,
    ]
    if not any(criteria):
        # Without a criterion the query is "every live book" (book-B-B8).
        console.print(
            "[red]Error: purge needs at least one criterion "
            "(--no-files, --no-supported-formats, --language, --format, --unread, "
            "--max-rating, --author, --subject).[/red]"
        )
        raise typer.Exit(code=1)
    if delete_files and not hard:
        console.print(
            "[red]Error: --delete-files requires --hard (an archived book keeps its "
            "files so it can be restored).[/red]"
        )
        raise typer.Exit(code=1)

    if not library_path.exists():
        console.print(f"[red]Error: Library not found: {safe(library_path)}[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)

        # Build filtered query (live books only).
        query = lib.query()
        if language:
            query = query.filter_by_language(language)
        if author:
            query = query.filter_by_author(author)
        if subject:
            query = query.filter_by_subject(subject)
        if format_filter:
            query = query.filter_by_format(format_filter)
        if unread:
            query = query.filter_by_reading_status("unread")

        books = query.all()

        # Rating is filtered here rather than with filter_by_rating, which
        # would join the personal-metadata table a second time.
        if max_rating is not None:
            books = [
                b for b in books
                if b.personal is not None and b.personal.rating is not None
                and b.personal.rating <= max_rating
            ]
        if no_files:
            books = [b for b in books if len(b.files) == 0]
        if no_supported_formats:
            SUPPORTED_FORMATS = {'pdf', 'epub', 'mobi', 'azw3', 'azw', 'djvu', 'fb2', 'txt'}
            books = [
                b for b in books
                if len(b.files) == 0 or not any(f.format.lower() in SUPPORTED_FORMATS for f in b.files)
            ]

        if not books:
            console.print("[yellow]No books match the specified criteria[/yellow]")
            lib.close()
            return

        action = "DELETE" if hard else "archive"
        table = Table(title=f"Books to {action if not dry_run else 'purge'} ({len(books)} total)")
        table.add_column("ID", style="cyan")
        table.add_column("Title", style="white")
        table.add_column("Authors", style="blue")
        table.add_column("Files", style="magenta")
        table.add_column("Language", style="green")

        for book in books[:20]:  # Show first 20
            authors = ", ".join(a.name for a in book.authors) or "Unknown"
            files = ", ".join(f.format for f in book.files) or "None"
            table.add_row(
                str(book.id),
                safe((book.title or "")[:50]),
                safe(authors[:30]),
                safe(files),
                safe(book.language or "?")
            )

        if len(books) > 20:
            table.add_row("...", f"and {len(books) - 20} more", "", "", "")

        console.print(table)

        if dry_run:
            console.print("\n[yellow]This is a DRY RUN - no changes will be made[/yellow]")
            console.print("[yellow]Use --execute to archive these books (add --hard to delete them)[/yellow]")
            lib.close()
            return

        if hard:
            console.print("\n[red]WARNING: this permanently deletes these books, their "
                          "reading sessions and reviews.[/red]")
            if delete_files:
                console.print("[red]This will also DELETE FILES from disk![/red]")
        else:
            console.print("\n[yellow]These books will be archived (restore with "
                          "`book-memex book restore <id>`).[/yellow]")

        if not typer.confirm("Are you sure you want to proceed?"):
            console.print("[yellow]Purge cancelled[/yellow]")
            lib.close()
            return

        # Library.delete_book handles soft delete, cascades, file and cover
        # removal, and the books_fts cleanup that a raw session.delete skipped.
        file_count = sum(len(b.files) for b in books) if delete_files else 0
        book_ids = [b.id for b in books]
        for book_id in book_ids:
            lib.delete_book(book_id, hard=hard, delete_files=delete_files)

        verb = "Deleted" if hard else "Archived"
        console.print(f"\n[green]✓ {verb} {len(book_ids)} books[/green]")
        if delete_files:
            console.print(f"[green]✓ Removed up to {file_count} files from disk[/green]")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error during purge: {safe(e)}[/red]")
        logger.exception("Error details:")
        raise typer.Exit(code=1)


@note_app.command(name="add")
def note_add(
    book_id: int = typer.Argument(..., help="Book ID (use 0 for collection-level note)"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library"),
    content: str = typer.Option(..., "--content", "-c", help="Your note (markdown)"),
    highlight: Optional[str] = typer.Option(None, "--highlight", "-H", help="Passage being annotated"),
    page: Optional[int] = typer.Option(None, "--page", "-p", help="Page number"),
    category: Optional[str] = typer.Option(None, "--category", help="Category for organization"),
):
    """Add marginalia to a book.

    Examples:
        book-memex note add 42 --content "Great explanation of algorithms"
        book-memex note add 42 --highlight "To be or not to be" --content "Hamlet's dilemma" --page 42
        book-memex note add 0 --content "Need a good intro to category theory" --category wishlist
    """

    library_path = resolve_library_path(library_path)

    if book_id < 0:
        console.print("[red]Error: book id must be positive (or 0 for a collection-level note)[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)
        try:
            # Validate before writing: the service silently skips unknown ids
            # and would commit a stray collection-level note (book-B-B18).
            book = None
            if book_id > 0:
                book = lib.get_book(book_id)
                if book is None:
                    archived = lib.get_book(book_id, include_archived=True) is not None
                    why = "is archived (restore it first)" if archived else "not found"
                    console.print(f"[red]Error: book {book_id} {why}; no note was added[/red]")
                    raise typer.Exit(code=1)

            entry_id = lib.add_marginalia(
                book_ids=[book_id] if book is not None else None,
                content=content,
                highlighted_text=highlight,
                page_number=page,
                category=category,
            )

            if book is not None:
                loc_info = f" (page {page})" if page else ""
                console.print(f"[green]✓ Added marginalia to '{safe(book.title)}'{loc_info}[/green]")
            else:
                console.print("[green]✓ Added collection-level marginalia[/green]")
            console.print(f"  ID: {entry_id}")
        finally:
            lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error adding marginalia: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@note_app.command(name="list")
def note_list(
    book_id: int = typer.Argument(..., help="Book ID"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library"),
    category: Optional[str] = typer.Option(None, "--category", help="Filter by category"),
):
    """List marginalia for a book.

    Example:
        book-memex note list 42
        book-memex note list 42 --category important
    """

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        book = lib.get_book(book_id)

        if not book:
            console.print(f"[yellow]Book {book_id} not found[/yellow]")
            lib.close()
            raise typer.Exit(code=1)

        from .services.marginalia_service import MarginaliaService
        service = MarginaliaService(lib.session)
        entries = service.list_for_book(book_id, category=category)

        if not entries:
            console.print(f"[yellow]No marginalia for '{safe(book.title)}'[/yellow]")
        else:
            console.print(f"\n[bold]Marginalia: {safe(book.title)}[/bold]\n")

            for i, m in enumerate(entries, 1):
                page_info = f" p.{m.page_number}" if m.page_number else ""
                cat_info = f" [{m.category}]" if m.category else ""
                pin = "📌 " if m.pinned else ""
                console.print(f"{pin}{i}.{page_info}{safe(cat_info)}")
                if m.highlighted_text:
                    console.print(f"   > {safe(m.highlighted_text, multiline=True)}")
                if m.content:
                    console.print(f"   {safe(m.content, multiline=True)}")
                cross = [b for b in m.books if b.id != book_id]
                if cross:
                    refs = ", ".join(f"'{b.title}'" for b in cross)
                    console.print(f"   [dim]Also: {safe(refs)}[/dim]")
                console.print(f"   [dim]ID: {m.id} | {m.created_at.strftime('%Y-%m-%d %H:%M')}[/dim]\n")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error listing marginalia: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@note_app.command(name="extract")
def note_extract(
    book_id: int = typer.Argument(..., help="Book ID"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library"),
    format_filter: Optional[str] = typer.Option(None, "--format", "-f", help="Extract from specific format (pdf, epub)"),
):
    """Extract highlights/notes from book files (PDF, EPUB) into marginalia.

    Examples:
        book-memex note extract 42                    # Extract from all formats
        book-memex note extract 42 --format pdf       # Extract only from PDF
    """
    from .services.annotation_extraction import extract_and_save_marginalia

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        book = lib.get_book(book_id)

        if not book:
            console.print(f"[red]Book {book_id} not found[/red]")
            lib.close()
            raise typer.Exit(code=1)

        console.print(f"[cyan]Extracting from: {safe(book.title)}[/cyan]")
        for f in book.files:
            filename = Path(f.path).name if f.path else "unknown"
            console.print(f"  [dim]- {safe(f.format.upper())}: {safe(filename)}[/dim]")

        count = extract_and_save_marginalia(lib, book_id, format_filter)

        if count > 0:
            console.print(f"[green]✓ Extracted {count} marginalia entries[/green]")
        else:
            console.print("[yellow]No new marginalia found to extract[/yellow]")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error extracting marginalia: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@note_app.command(name="export")
def note_export(
    book_id: int = typer.Argument(..., help="Book ID"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library"),
    output: Optional[Path] = typer.Option(None, "--output", "-o", help="Output file (default: stdout)"),
    format_type: str = typer.Option("markdown", "--format", "-f", help="Output format (markdown, json)"),
):
    """Export marginalia for a book.

    Examples:
        book-memex note export 42                          # Print as markdown
        book-memex note export 42 -o notes.json -f json    # Save as JSON
    """
    from .services.marginalia_service import MarginaliaService

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        book = lib.get_book(book_id)

        if not book:
            console.print(f"[red]Book {book_id} not found[/red]")
            lib.close()
            raise typer.Exit(code=1)

        service = MarginaliaService(lib.session)
        result = service.export(book_id, format_type=format_type)

        if output:
            output.write_text(result)
            count = service.count(book_id)
            console.print(f"[green]✓ Exported {count} marginalia to {safe(output)}[/green]")
        else:
            _emit(result)

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error exporting marginalia: {safe(e)}[/red]")
        raise typer.Exit(code=1)


# ============================================================================
# Export Commands
# ============================================================================

@export_app.command(name="json")
def export_json(
    library_path: Path = typer.Argument(..., help="Path to library"),
    output_file: Path = typer.Argument(..., help="Output JSON file"),
    include_marginalia: bool = typer.Option(True, "--marginalia/--no-marginalia", help="Include marginalia"),
    view: Optional[str] = typer.Option(None, "--view", "-V", help="Export only books from this view"),
):
    """
    Export library to JSON format.

    Examples:
        book-memex export json ~/my-library ~/backup.json
        book-memex export json ~/my-library ~/favorites.json --view favorites
    """
    import json
    from .exports.timestamps import now_utc_z, utc_z

    if not library_path.exists():
        console.print(f"[red]Error: Library not found: {safe(library_path)}[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)

        # Get books from view or all books
        if view:
            from .views import ViewService
            svc = ViewService(lib.session)
            transformed = svc.evaluate(view)
            books = [tb.book for tb in transformed]
            console.print(f"[blue]Exporting view '{safe(view)}' ({len(books)} books)...[/blue]")
        else:
            books = preload_books(lib.session, lib.get_all_books())

        export_data = {
            "exported_at": now_utc_z(),
            "total_books": len(books),
            "books": []
        }

        for book in books:
            book_data = {
                "id": book.id,
                "unique_id": book.unique_id,
                "title": book.title,
                "subtitle": book.subtitle,
                "authors": [a.name for a in book.authors],
                "subjects": [s.name for s in book.subjects],
                "language": book.language,
                "publisher": book.publisher,
                "publication_date": book.publication_date,
                "description": book.description,
                "page_count": book.page_count,
                "word_count": book.word_count,
                "files": [{"format": f.format, "size": f.size_bytes, "path": f.path} for f in book.files],
                "created_at": utc_z(book.created_at),
            }

            # Add personal metadata if exists
            if book.personal:
                book_data["personal"] = {
                    "reading_status": book.personal.reading_status,
                    "reading_progress": book.personal.reading_progress,
                    "rating": book.personal.rating,
                    "favorite": book.personal.favorite,
                    "tags": book.personal.personal_tags
                }

            # Add marginalia if requested
            if include_marginalia:
                book_data["marginalia"] = [
                    {
                        "id": m.id,
                        "content": m.content,
                        "highlighted_text": m.highlighted_text,
                        "page": m.page_number,
                        "category": m.category,
                        "created_at": utc_z(m.created_at),
                    }
                    for m in book.marginalia
                    if m.archived_at is None
                ]

            export_data["books"].append(book_data)

        # Write JSON file
        with open(output_file, 'w', encoding='utf-8') as f:
            json.dump(export_data, f, indent=2, ensure_ascii=False)

        console.print(f"[green]✓ Exported {len(books)} books to {safe(output_file)}[/green]")
        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error exporting to JSON: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@export_app.command(name="csv")
def export_csv(
    library_path: Path = typer.Argument(..., help="Path to library"),
    output_file: Path = typer.Argument(..., help="Output CSV file"),
    view: Optional[str] = typer.Option(None, "--view", "-V", help="Export only books from this view"),
):
    """
    Export library to CSV format.

    Examples:
        book-memex export csv ~/my-library ~/books.csv
        book-memex export csv ~/my-library ~/programming.csv --view programming
    """
    import csv

    if not library_path.exists():
        console.print(f"[red]Error: Library not found: {safe(library_path)}[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)

        # Get books from view or all books
        if view:
            from .views import ViewService
            svc = ViewService(lib.session)
            transformed = svc.evaluate(view)
            books = [tb.book for tb in transformed]
            console.print(f"[blue]Exporting view '{safe(view)}' ({len(books)} books)...[/blue]")
        else:
            books = preload_books(lib.session, lib.get_all_books())

        # Write CSV file
        with open(output_file, 'w', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)

            # Header
            writer.writerow([
                'ID', 'Title', 'Authors', 'Publisher', 'Publication Date',
                'Language', 'Subjects', 'Page Count', 'Rating', 'Favorite',
                'Reading Status', 'Tags', 'Formats'
            ])

            # Data
            for book in books:
                authors = '; '.join(a.name for a in book.authors)
                subjects = '; '.join(s.name for s in book.subjects)
                formats = ', '.join(f.format for f in book.files)

                rating = book.personal.rating if book.personal else None
                favorite = book.personal.favorite if book.personal else False
                status = book.personal.reading_status if book.personal else 'unread'
                tags = ', '.join(book.personal.personal_tags) if book.personal and book.personal.personal_tags else ''

                writer.writerow([
                    book.id,
                    book.title,
                    authors,
                    book.publisher or '',
                    book.publication_date or '',
                    book.language or '',
                    subjects,
                    book.page_count or '',
                    rating or '',
                    favorite,
                    status,
                    tags,
                    formats
                ])

        console.print(f"[green]✓ Exported {len(books)} books to {safe(output_file)}[/green]")
        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error exporting to CSV: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@export_app.command(name="html")
def export_html(
    library_path: Path = typer.Argument(..., help="Path to library"),
    output_file: Path = typer.Argument(..., help="Output HTML file"),
    include_stats: bool = typer.Option(True, "--stats/--no-stats", help="Include library statistics"),
    base_url: str = typer.Option("", "--base-url", help="Base URL for file links (e.g., '/library' or 'https://example.com/books')"),
    copy_files: bool = typer.Option(False, "--copy", help="Copy referenced files to output directory"),
    view: Optional[str] = typer.Option(None, "--view", "-V", help="Export only books from this view"),
    # Filtering options (ignored if --view is specified)
    language: Optional[str] = typer.Option(None, "--language", help="Filter by language code (e.g., 'en', 'es')"),
    author: Optional[str] = typer.Option(None, "--author", help="Filter by author name (partial match)"),
    subject: Optional[str] = typer.Option(None, "--subject", help="Filter by subject/tag (partial match)"),
    format_filter: Optional[str] = typer.Option(None, "--format", help="Filter by file format (e.g., 'pdf', 'epub')"),
    has_files: bool = typer.Option(True, "--has-files/--no-files", help="Only include books with file attachments"),
    favorite: Optional[bool] = typer.Option(None, "--favorite", help="Filter by favorite status"),
    min_rating: Optional[int] = typer.Option(None, "--min-rating", help="Minimum rating (1-5)"),
):
    """
    Export library to a self-contained HTML5 file.

    Creates an interactive, searchable, filterable catalog that works offline.
    All metadata including contributors, series, keywords, etc. is preserved.

    File links are included in the export. Use --base-url to set the URL prefix for files
    when deploying to a web server (e.g., Hugo site).

    Use --copy to copy only the referenced files to the output directory, avoiding duplication
    of the entire library.

    Examples:
        # Basic export with relative paths
        book-memex export html ~/my-library ~/library.html

        # Export a view
        book-memex export html ~/my-library ~/favorites.html --view favorites

        # Export for Hugo deployment with file copying
        book-memex export html ~/my-library ~/hugo/static/library.html \\
            --base-url /library --copy

        # Export only English PDFs rated 4+
        book-memex export html ~/my-library ~/library.html \\
            --language en --format pdf --min-rating 4
    """
    from .exports.html_library import export_to_html
    import shutil

    if not library_path.exists():
        console.print(f"[red]Error: Library not found: {safe(library_path)}[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)

        # Get books from view or apply filters
        if view:
            from .views import ViewService
            svc = ViewService(lib.session)
            transformed = svc.evaluate(view)
            books = [tb.book for tb in transformed]
            console.print(f"[blue]Exporting view '{safe(view)}' to HTML ({len(books)} books)...[/blue]")
        else:
            console.print("[blue]Exporting library to HTML...[/blue]")
            # Build filtered query
            query = lib.query()

            # Apply filters
            if language:
                query = query.filter_by_language(language)
            if author:
                query = query.filter_by_author(author)
            if subject:
                query = query.filter_by_subject(subject)
            if format_filter:
                query = query.filter_by_format(format_filter)
            if favorite is not None:
                query = query.filter_by_favorite(favorite)
            if min_rating:
                query = query.filter_by_rating(min_rating)

            books = preload_books(lib.session, query.all())

        # Filter out books without files if requested
        if has_files:
            books = [b for b in books if len(b.files) > 0]

        if not books:
            console.print("[yellow]No books match the specified filters[/yellow]")
            lib.close()
            return

        # Copy files if requested
        if copy_files:
            output_dir = output_file.parent
            if not base_url:
                console.print("[yellow]Warning: --copy requires --base-url to be set[/yellow]")
                console.print("[yellow]Files will be copied but may not resolve correctly[/yellow]")

            # Determine copy destination
            if base_url.startswith(('http://', 'https://')):
                console.print("[red]Error: --copy cannot be used with full URLs in --base-url[/red]")
                console.print("[red]Use a relative path like '/library' instead[/red]")
                lib.close()
                raise typer.Exit(code=1)

            # Copy files to output_dir / base_url (stripping leading /)
            copy_dest = output_dir / base_url.lstrip('/')
            copy_dest.mkdir(parents=True, exist_ok=True)

            console.print(f"[blue]Copying files to {safe(copy_dest)}...[/blue]")
            files_copied = 0
            covers_copied = 0
            total_size = 0

            for book in books:
                # Copy ebook files
                for file in book.files:
                    src = library_path / file.path
                    dest = copy_dest / file.path

                    if src.exists():
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, dest)
                        files_copied += 1
                        total_size += file.size_bytes

                # Copy cover images
                for cover in book.covers:
                    src = library_path / cover.path
                    dest = copy_dest / cover.path

                    if src.exists():
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, dest)
                        covers_copied += 1
                        total_size += src.stat().st_size

            console.print(f"[green]✓ Copied {files_copied} files and {covers_copied} covers ({total_size / (1024**2):.1f} MB)[/green]")

        # Gather views data for sidebar navigation
        from .views import ViewService
        views_svc = ViewService(lib.session)
        all_views = views_svc.list(include_builtin=True)

        # Build book_ids for each view based on current books. Each view is
        # one ordered id query in SQL; no books are loaded (book-B-P5).
        book_ids_set = {b.id for b in books}
        views_data = []
        for v in all_views:
            try:
                view_book_ids = [
                    bid for bid in views_svc.evaluate_ids(v['name']) if bid in book_ids_set
                ]
                if view_book_ids:  # Only include views with matching books
                    views_data.append({
                        'name': v['name'],
                        'description': v.get('description', ''),
                        'book_ids': view_book_ids,
                        'builtin': v.get('builtin', False)
                    })
            except Exception as exc:
                # A broken view must not stop the export, but leaving it out
                # of the sidebar silently hid the reason (review B-R6).
                err_console.print(
                    f"[yellow]View '{safe(v['name'])}' left out of the sidebar: {safe(exc)}[/yellow]"
                )

        export_to_html(books, output_file, include_stats=include_stats, base_url=base_url, views=views_data)

        console.print(f"[green]✓ Exported {len(books)} books to {safe(output_file)}[/green]")
        if base_url:
            console.print(f"  File links will use base URL: {safe(base_url)}")
        console.print(f"  Open {safe(output_file)} in a web browser to view your library")
        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error exporting to HTML: {safe(e)}[/red]")
        logger.exception("Error details:")
        raise typer.Exit(code=1)


@export_app.command(name="opds")
def export_opds(
    library_path: Path = typer.Argument(..., help="Path to library"),
    output_file: Path = typer.Argument(..., help="Output OPDS catalog file (e.g., catalog.xml)"),
    title: str = typer.Option("book-memex Library", "--title", "-t", help="Catalog title"),
    subtitle: str = typer.Option("", "--subtitle", help="Catalog subtitle/description"),
    base_url: str = typer.Option("", "--base-url", help="Base URL for file/cover links"),
    copy_files: bool = typer.Option(False, "--copy-files", help="Copy ebook files to output directory"),
    copy_covers: bool = typer.Option(False, "--copy-covers", help="Copy cover images to output directory"),
    view: Optional[str] = typer.Option(None, "--view", "-V", help="Export only books from this view"),
    # Filtering options (ignored if --view is specified)
    language: Optional[str] = typer.Option(None, "--language", help="Filter by language code"),
    author: Optional[str] = typer.Option(None, "--author", help="Filter by author name"),
    subject: Optional[str] = typer.Option(None, "--subject", help="Filter by subject/tag"),
    format_filter: Optional[str] = typer.Option(None, "--format", help="Filter by file format"),
    has_files: bool = typer.Option(True, "--has-files/--no-files", help="Only include books with files"),
    favorite: Optional[bool] = typer.Option(None, "--favorite", help="Filter by favorite status"),
    min_rating: Optional[int] = typer.Option(None, "--min-rating", help="Minimum rating (1-5)"),
):
    """
    Export library to an OPDS catalog file.

    Creates an OPDS 1.2 compatible Atom feed that can be served from any
    static file host or used with OPDS reader apps (Foliate, KOReader, etc.).

    The catalog includes metadata, cover images, and download links for all books.
    Use --copy-files and --copy-covers to create a self-contained export.

    Examples:
        # Basic catalog export
        book-memex export opds ~/my-library ~/public/catalog.xml

        # Export a view
        book-memex export opds ~/my-library ~/public/favorites.xml --view favorites

        # Full export with files for static hosting
        book-memex export opds ~/my-library ~/public/catalog.xml \\
            --base-url https://example.com/library \\
            --copy-files --copy-covers

        # Export only favorites
        book-memex export opds ~/my-library ~/catalog.xml --favorite
    """
    from .exports.opds_export import export_to_opds

    if not library_path.exists():
        console.print(f"[red]Error: Library not found: {safe(library_path)}[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)

        # Get books from view or apply filters
        if view:
            from .views import ViewService
            svc = ViewService(lib.session)
            transformed = svc.evaluate(view)
            books = [tb.book for tb in transformed]
            console.print(f"[blue]Exporting view '{safe(view)}' to OPDS catalog ({len(books)} books)...[/blue]")
        else:
            console.print("[blue]Exporting library to OPDS catalog...[/blue]")
            # Build filtered query
            query = lib.query()

            # Apply filters
            if language:
                query = query.filter_by_language(language)
            if author:
                query = query.filter_by_author(author)
            if subject:
                query = query.filter_by_subject(subject)
            if format_filter:
                query = query.filter_by_format(format_filter)
            if favorite is not None:
                query = query.filter_by_favorite(favorite)
            if min_rating:
                query = query.filter_by_rating(min_rating)

            books = preload_books(lib.session, query.all())

        # Filter out books without files if requested
        if has_files:
            books = [b for b in books if len(b.files) > 0]

        console.print(f"  Exporting {len(books)} books...")

        stats = export_to_opds(
            books=books,
            output_path=output_file,
            library_path=library_path,
            title=title,
            subtitle=subtitle,
            base_url=base_url,
            copy_files=copy_files,
            copy_covers=copy_covers,
        )

        console.print(f"[green]✓ Exported {stats['books']} books to {safe(output_file)}[/green]")

        if copy_files:
            console.print(f"  Files copied: {stats['files_copied']}")
        if copy_covers:
            console.print(f"  Covers copied: {stats['covers_copied']}")
        if stats['errors']:
            console.print(f"[yellow]  Warnings: {len(stats['errors'])} errors during export[/yellow]")
            for error in stats['errors'][:5]:
                console.print(f"    - {safe(error)}")

        if base_url:
            console.print(f"  Links use base URL: {safe(base_url)}")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error exporting to OPDS: {safe(e)}[/red]")
        logger.exception("Error details:")
        raise typer.Exit(code=1)


@export_app.command(name="goodreads")
def export_goodreads(
    library_path: Path = typer.Argument(..., help="Path to library"),
    output_file: Path = typer.Argument(..., help="Output CSV file"),
    view: Optional[str] = typer.Option(None, "--view", "-V", help="Export only books from this view"),
):
    """
    Export library to Goodreads-compatible CSV format.

    Creates a CSV file that can be imported into Goodreads using their
    import feature at https://www.goodreads.com/review/import

    The export includes:
    - Title, Author, Additional Authors
    - ISBN/ISBN13
    - Rating (converted to 1-5 stars)
    - Reading status (read, currently-reading, to-read)
    - Bookshelves (from tags)
    - Page count, Publisher, Publication year

    Examples:
        book-memex export goodreads ~/my-library ~/goodreads.csv
        book-memex export goodreads ~/my-library ~/favorites.csv --view favorites
    """
    from .services.export_service import ExportService

    if not library_path.exists():
        console.print(f"[red]Error: Library not found: {safe(library_path)}[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)

        # Get books from view or all books
        if view:
            from .views import ViewService
            svc = ViewService(lib.session)
            transformed = svc.evaluate(view)
            books = [tb.book for tb in transformed]
            console.print(f"[blue]Exporting view '{safe(view)}' to Goodreads format ({len(books)} books)...[/blue]")
        else:
            books = preload_books(lib.session, lib.get_all_books())
            console.print(f"[blue]Exporting {len(books)} books to Goodreads format...[/blue]")

        export_svc = ExportService(lib.session, library_path)
        csv_content = export_svc.export_goodreads_csv(books)

        with open(output_file, 'w', encoding='utf-8') as f:
            f.write(csv_content)

        console.print(f"[green]✓ Exported {len(books)} books to {safe(output_file)}[/green]")
        console.print("  Import this file at: https://www.goodreads.com/review/import")
        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error exporting to Goodreads format: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@export_app.command(name="calibre")
def export_calibre(
    library_path: Path = typer.Argument(..., help="Path to library"),
    output_file: Path = typer.Argument(..., help="Output CSV file"),
    view: Optional[str] = typer.Option(None, "--view", "-V", help="Export only books from this view"),
):
    """
    Export library to Calibre-compatible CSV format.

    Creates a CSV file that can be used with Calibre's import features
    or the calibredb command-line tool.

    The export includes:
    - Title, Authors, Author Sort
    - Publisher, Publication Date
    - Languages, Rating (converted to 0-10 scale)
    - Tags (subjects, hierarchical tags, reading status)
    - Series and Series Index
    - Identifiers (ISBN, ASIN, etc.)
    - Comments/Description

    Examples:
        book-memex export calibre ~/my-library ~/calibre.csv
        book-memex export calibre ~/my-library ~/programming.csv --view programming
    """
    from .services.export_service import ExportService

    if not library_path.exists():
        console.print(f"[red]Error: Library not found: {safe(library_path)}[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)

        # Get books from view or all books
        if view:
            from .views import ViewService
            svc = ViewService(lib.session)
            transformed = svc.evaluate(view)
            books = [tb.book for tb in transformed]
            console.print(f"[blue]Exporting view '{safe(view)}' to Calibre format ({len(books)} books)...[/blue]")
        else:
            books = preload_books(lib.session, lib.get_all_books())
            console.print(f"[blue]Exporting {len(books)} books to Calibre format...[/blue]")

        export_svc = ExportService(lib.session, library_path)
        csv_content = export_svc.export_calibre_csv(books)

        with open(output_file, 'w', encoding='utf-8') as f:
            f.write(csv_content)

        console.print(f"[green]✓ Exported {len(books)} books to {safe(output_file)}[/green]")
        console.print("  Use with: calibredb add --from-csv <file>")
        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error exporting to Calibre format: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@export_app.command(name="html-app")
def export_html_app(
    library_path: Path = typer.Argument(..., help="Path to library"),
    output_path: Path = typer.Argument(
        ...,
        help="Output .html file path. '.html' auto-appended if missing.",
    ),
):
    """Export the library as a self-contained single-file HTML SPA.

    One portable .html file with vendored sql.js, gzipped database, and
    hash routing. No network requests; opens in any modern browser.

    Example:
        book-memex export html-app ~/my-library ~/archive.html
    """

    if not library_path.exists():
        console.print(f"[red]Error: Library not found: {safe(library_path)}[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)
        result = lib.export_html_app(output_path)
        lib.close()
    except typer.Exit:
        raise
    except Exception as exc:
        console.print(f"[red]Error exporting html-app: {safe(exc)}[/red]")
        raise typer.Exit(code=1) from exc

    mb = result["html_bytes"] / (1024 * 1024)
    console.print(
        f"[green]Wrote {safe(result['path'])} ({mb:.1f} MB); "
        f"DB: {result['original_db_bytes']:,} -> "
        f"{result['embedded_db_bytes']:,} bytes gzipped[/green]"
    )


@export_app.command(name="arkiv")
def export_arkiv(
    library_path: Path = typer.Argument(..., help="Path to library"),
    output_path: Path = typer.Argument(
        ...,
        help=(
            "Output path. If it ends in .zip or .tar.gz/.tgz the bundle is "
            "written as a single compressed archive; any other path is a "
            "directory containing records.jsonl, schema.yaml, and README.md."
        ),
    ),
):
    """Export the library to an arkiv bundle (directory / zip / tar.gz).

    The bundle contains ``records.jsonl`` (one JSON record per book,
    marginalia, and reading session), ``schema.yaml`` (per-kind field
    docs and live counts), and ``README.md`` (ECHO frontmatter + the
    round-trip import command).

    Examples:
        book-memex export arkiv ~/my-library ~/archive/
        book-memex export arkiv ~/my-library ~/archive.zip
        book-memex export arkiv ~/my-library ~/archive.tar.gz
    """

    if not library_path.exists():
        console.print(f"[red]Error: Library not found: {safe(library_path)}[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)
        result = lib.export_arkiv(output_path)
        lib.close()
    except typer.Exit:
        raise
    except Exception as exc:
        console.print(f"[red]Error exporting arkiv: {safe(exc)}[/red]")
        raise typer.Exit(code=1) from exc

    counts = result.get("counts", {})
    console.print(
        f"[green]Exported {counts.get('book', 0)} books, "
        f"{counts.get('marginalia', 0)} marginalia, "
        f"{counts.get('reading', 0)} reading sessions to {safe(result['path'])} "
        f"({result['format']})[/green]"
    )


@import_app.command(name="arkiv")
def import_arkiv(
    library_path: Path = typer.Argument(..., help="Path to library"),
    bundle_path: Path = typer.Argument(
        ...,
        help=(
            "Path to an arkiv bundle (directory, .zip, .tar.gz, .tgz, "
            ".jsonl, or .jsonl.gz)."
        ),
    ),
    merge: bool = typer.Option(
        False,
        "--merge",
        help=(
            "Apply newer records over existing ones (last writer wins by "
            "updated_at; empty fields never clear local values, links are "
            "unioned, a local archive is never undone)."
        ),
    ),
):
    """Import an arkiv bundle into the library.

    Books are inserted by ``unique_id``; existing rows keep their local
    values (tags, personal metadata, etc. survive) unless --merge finds a
    newer record. Marginalia and reading sessions are matched by UUID.
    Reading sessions whose parent book is not present locally are
    reported as orphaned and skipped. The import is one transaction.
    """
    from .services.arkiv_import import detect as detect_arkiv

    if not library_path.exists():
        console.print(f"[red]Error: Library not found: {safe(library_path)}[/red]")
        raise typer.Exit(code=1)

    if not detect_arkiv(bundle_path):
        console.print(
            f"[red]{safe(bundle_path)} does not look like a book-memex arkiv bundle[/red]"
        )
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path, create=True)
        stats = lib.import_arkiv(bundle_path, merge=merge)
        lib.close()
    except typer.Exit:
        raise
    except Exception as exc:
        console.print(f"[red]Error importing arkiv: {safe(exc)}[/red]")
        raise typer.Exit(code=1) from exc

    console.print(
        f"[green]Books: {stats['books_added']} added, "
        f"{stats['books_skipped_existing']} already present"
        f" ({stats.get('books_updated', 0)} updated)[/green]"
    )
    if stats["marginalia_seen"]:
        console.print(
            f"[green]Marginalia: {stats['marginalia_added']} added, "
            f"{stats['marginalia_skipped_existing']} already present"
            f" ({stats.get('marginalia_updated', 0)} updated)[/green]"
        )
    if stats["reading_seen"]:
        orphaned = stats["reading_orphaned"]
        console.print(
            f"[green]Reading sessions: {stats['reading_added']} added, "
            f"{stats['reading_skipped_existing']} skipped"
            + (f", {orphaned} orphaned (book not found)" if orphaned else "")
            + "[/green]"
        )


@export_app.command(name="echo")
def export_echo(
    library_path: Path = typer.Argument(..., help="Path to library"),
    output_dir: Path = typer.Argument(..., help="Output directory for ECHO archive"),
    view: Optional[str] = typer.Option(None, "--view", "-V", help="Export only books from this view"),
    include_db: bool = typer.Option(
        False, "--db/--no-db",
        help="Also write library.db, a full recovery snapshot of the database. It is "
        "private: it holds archived books, notes and reading sessions, so the bundle "
        "is then a recovery bundle, not a publication. Off by default; never with --view.",
    ),
    owner_name: str = typer.Option("Unknown", "--owner", help="Owner name for README"),
):
    """
    Export library to ECHO-compliant archive format.

    Creates an ECHO-compliant directory with:
    - README.md explaining the archive and naming its profile
    - books.jsonl (one book per line)
    - covers/ directory with cover images
    - by-author/ directory with markdown indexes
    - library.db only with --db (see below)

    Profile (contract C20): by default this is a publication. It is built
    from an explicit list of book fields, and archived books are left out.

    --db adds library.db, a backup-API snapshot of the whole database:
    archived books, every note and every reading session. That makes the
    directory a private recovery bundle, and its README says so. With --view
    the database is never included, since it holds books outside the view.

    ECHO is a philosophy for durable personal data archives.
    Learn more: https://github.com/alextowell/longecho

    Examples:
        book-memex export echo ~/my-library ~/archive/
        book-memex export echo ~/my-library ~/archive/ --owner "John Doe"
        book-memex export echo ~/my-library ~/archive/ --view favorites
        book-memex export echo ~/my-library ~/backup/ --db    # private recovery bundle
    """
    from .exports.echo_export import export_echo as do_echo_export
    from .exports.timestamps import utc_z

    if not library_path.exists():
        console.print(f"[red]Error: Library not found: {safe(library_path)}[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)

        # Get books from view or all books
        if view:
            from .views import ViewService
            svc = ViewService(lib.session)
            transformed = svc.evaluate(view)
            books = [tb.book for tb in transformed]
            console.print(f"[blue]Exporting view '{safe(view)}' to ECHO format ({len(books)} books)...[/blue]")
        else:
            books = preload_books(lib.session, lib.get_all_books())
            console.print(f"[blue]Exporting {len(books)} books to ECHO format...[/blue]")

        # Convert books to entry dicts for the exporter
        entries = []
        for book in books:
            # Get ISBN from identifiers
            isbn = None
            if book.identifiers:
                for ident in book.identifiers:
                    if ident.scheme and ident.scheme.lower() == 'isbn':
                        isbn = ident.value
                        break

            # Get cover path from covers
            cover_path = None
            if book.covers:
                cover_path = book.covers[0].path if book.covers[0].path else None

            # Get personal metadata
            pm = book.personal
            entry = {
                "id": book.id,
                "title": book.title,
                "creators": [a.name for a in book.authors] if book.authors else [],
                "language": book.language,
                "publisher": book.publisher,
                "published_date": book.publication_date,
                "isbn": isbn,
                "subjects": [s.name for s in book.subjects] if book.subjects else [],
                "description": book.description,
                "file_paths": [bf.path for bf in book.files] if book.files else [],
                "file_formats": [bf.format for bf in book.files] if book.files else [],
                "cover_path": cover_path,
                "added_at": utc_z(book.created_at),
                "status": pm.reading_status if pm else None,
                "rating": pm.rating if pm else None,
                "favorite": pm.favorite if pm else False,
                "tags": [t.name for t in book.tags] if book.tags else [],
            }
            entries.append(entry)

        # The database holds every book (archived ones included), notes and
        # reading sessions. A publication never ships it (contract C20,
        # review B-R3); --db opts in to a private recovery bundle, and a
        # subset export never ships it (book-B-B1).
        db_path = None
        if view:
            if include_db:
                console.print(
                    "[yellow]--db ignored with --view: the database contains books "
                    "outside the view.[/yellow]"
                )
        elif include_db:
            db_path = lib.db_path
            err_console.print(
                "[yellow]--db: library.db is a full recovery snapshot (archived books, "
                "notes, reading sessions). This directory is private; do not publish "
                "it.[/yellow]"
            )

        result = do_echo_export(
            library_path=library_path,
            output_dir=output_dir,
            db_path=db_path,
            entries=entries,
            owner_name=owner_name
        )

        console.print(f"[green]✓ Exported {result['total_exported']} books to ECHO archive[/green]")
        console.print(f"  Output: {safe(result['output_dir'])}")
        console.print(f"  Authors: {result['authors']}")
        console.print(f"  Covers: {result['covers_copied']}")
        if result['db_included']:
            console.print("  Database: included (profile: recovery, private)")
        else:
            console.print("  Profile: publication (archived books left out)")
        # A literal placeholder, not the path (closure D13): the path is
        # named on the Output line above.
        console.print("\n  Verify with `longecho check <output dir>`", soft_wrap=True)
        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error exporting to ECHO format: {safe(e)}[/red]")
        logger.exception("Error details:")
        raise typer.Exit(code=1)


@book_app.command(name="read")
def read_book(
    book_id: int = typer.Argument(..., help="Book ID to read"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    text: bool = typer.Option(False, "--text", help="Display extracted text in console"),
    page: Optional[int] = typer.Option(None, "--page", help="View specific page (for text mode)"),
    format_choice: Optional[str] = typer.Option(None, "--format", help="Choose specific format (pdf, epub, txt, etc.)")
):
    """
    Read/view a book's content.

    Without --text: Opens the ebook file in the default application.
    With --text: Displays extracted text in the console with paging.
    If no library path is specified, uses the default from config.

    Examples:
        book-memex book read 42                  # Open book in default app
        book-memex book read 42 --text           # Display extracted text
        book-memex book read 42 --text --page 5  # View specific page
    """
    import subprocess
    import platform

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        book = lib.get_book(book_id)

        if not book:
            console.print(f"[red]Book with ID {book_id} not found[/red]")
            lib.close()
            raise typer.Exit(code=1)

        if text:
            # Display extracted text in console
            # ExtractedText is linked to File, not Book directly
            extracted_text = None
            for file in book.files:
                if file.extracted_text and file.extracted_text.content:
                    extracted_text = file.extracted_text.content
                    break

            if not extracted_text:
                console.print(f"[yellow]No extracted text available for '{safe(book.title)}'[/yellow]")
                console.print("[dim]Try re-importing the book with text extraction enabled[/dim]")
                lib.close()
                raise typer.Exit(code=1)

            # Display book info
            console.print(f"\n[bold blue]{safe(book.title)}[/bold blue]")
            if book.authors:
                console.print(f"[dim]by {safe(', '.join(a.name for a in book.authors))}[/dim]")
            console.print()

            # If page specified, try to show just that page
            # (This is approximate - we don't have exact page boundaries)
            if page is not None:
                # Estimate ~400 words per page
                words = extracted_text.split()
                words_per_page = 400
                start_idx = (page - 1) * words_per_page
                end_idx = start_idx + words_per_page

                if start_idx >= len(words):
                    console.print(f"[yellow]Page {page} exceeds document length[/yellow]")
                    lib.close()
                    raise typer.Exit(code=1)

                page_words = words[start_idx:end_idx]
                text_content = ' '.join(page_words)
                console.print(f"[dim]Approximate page {page} (words {start_idx+1}-{end_idx}):[/dim]\n")
                console.print(safe(text_content, multiline=True))
            else:
                # Show full text with paging
                # Use rich pager for long text
                with console.pager(styles=True):
                    console.print(safe(extracted_text, multiline=True))
        else:
            # Open file in default application
            if not book.files:
                console.print(f"[yellow]No files available for '{safe(book.title)}'[/yellow]")
                lib.close()
                raise typer.Exit(code=1)

            # Select file to open
            file_to_open = None
            if format_choice:
                # Find file matching requested format
                for f in book.files:
                    if f.format.lower() == format_choice.lower():
                        file_to_open = f
                        break
                if not file_to_open:
                    console.print(f"[yellow]No {safe(format_choice)} file found for this book[/yellow]")
                    console.print(f"Available formats: {safe(', '.join(f.format for f in book.files))}")
                    lib.close()
                    raise typer.Exit(code=1)
            else:
                # Use first file (prefer PDF > EPUB > others)
                formats_priority = ['pdf', 'epub', 'mobi', 'azw3', 'txt']
                for fmt in formats_priority:
                    for f in book.files:
                        if f.format.lower() == fmt:
                            file_to_open = f
                            break
                    if file_to_open:
                        break

                if not file_to_open:
                    file_to_open = book.files[0]

            file_path = library_path / file_to_open.path

            if not file_path.exists():
                console.print(f"[red]File not found: {safe(file_path)}[/red]")
                lib.close()
                raise typer.Exit(code=1)

            console.print(f"[blue]Opening '{safe(book.title)}' ({safe(file_to_open.format)})[/blue]")

            # Open with default application based on OS
            system = platform.system()
            try:
                if system == 'Darwin':  # macOS
                    subprocess.run(['open', str(file_path)], check=True)
                elif system == 'Windows':
                    subprocess.run(['start', '', str(file_path)], shell=True, check=True)
                else:  # Linux and others
                    subprocess.run(['xdg-open', str(file_path)], check=True)

                console.print("[green]✓ File opened successfully[/green]")
            except subprocess.CalledProcessError as e:
                console.print(f"[red]Failed to open file: {safe(e)}[/red]")
                console.print(f"[dim]File location: {safe(file_path)}[/dim]")
                lib.close()
                raise typer.Exit(code=1)

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error viewing book: {safe(e)}[/red]")
        raise typer.Exit(code=1)


# ============================================================================
# BOOK REVIEW COMMANDS (book-memex book review ...)
# ============================================================================

@review_app.command(name="add")
def review_add(
    book_id: int = typer.Argument(..., help="Book ID"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    content: str = typer.Option(..., "--content", "-c", help="Review text (markdown supported)"),
    title: Optional[str] = typer.Option(None, "--title", "-t", help="Review headline/title"),
    rating: Optional[float] = typer.Option(None, "--rating", "-r", help="Rating (1-5 stars)"),
    review_type: str = typer.Option("personal", "--type", help="Review type: personal, summary, critique, notes"),
):
    """
    Add a review to a book.

    Reviews can be personal thoughts, summaries, critiques, or reading notes.
    They are separate from simple star ratings.

    Examples:
        book-memex book review add 42 --content "An excellent introduction to algorithms"
        book-memex book review add 42 -c "Great book!" -t "Highly Recommended" -r 5
        book-memex book review add 42 -c "Key points: ..." --type summary
    """

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        book = lib.get_book(book_id)

        if not book:
            console.print(f"[red]Book {book_id} not found[/red]")
            lib.close()
            raise typer.Exit(code=1)

        # Validate rating
        if rating is not None and not (1 <= rating <= 5):
            console.print("[red]Rating must be between 1 and 5[/red]")
            lib.close()
            raise typer.Exit(code=1)

        # Validate review type
        valid_types = ['personal', 'summary', 'critique', 'notes']
        if review_type not in valid_types:
            console.print(f"[red]Invalid review type. Use: {', '.join(valid_types)}[/red]")
            lib.close()
            raise typer.Exit(code=1)

        review_id = lib.add_review(
            book_id=book_id,
            content=content,
            title=title,
            rating=rating,
            review_type=review_type
        )

        console.print(f"[green]✓ Added {safe(review_type)} review to '{safe(book.title)}'[/green]")
        console.print(f"  Review ID: {review_id}")
        if title:
            console.print(f"  Title: {safe(title)}")
        if rating:
            console.print(f"  Rating: {'★' * int(rating)}{'☆' * (5 - int(rating))}")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error adding review: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@review_app.command(name="list")
def review_list(
    book_id: int = typer.Argument(..., help="Book ID"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    format: str = typer.Option("table", "--format", "-f", help="Output format: table, json, markdown"),
):
    """
    List all reviews for a book.

    Examples:
        book-memex book review list 42
        book-memex book review list 42 --format json
        book-memex book review list 42 --format markdown
    """
    import json

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        book = lib.get_book(book_id)

        if not book:
            console.print(f"[red]Book {book_id} not found[/red]")
            lib.close()
            raise typer.Exit(code=1)

        reviews = lib.get_reviews(book_id)

        if not reviews:
            console.print(f"[yellow]No reviews found for '{safe(book.title)}'[/yellow]")
            lib.close()
            return

        if format == "json":
            data = []
            for r in reviews:
                data.append({
                    "id": r.id,
                    "title": r.title,
                    "content": r.content,
                    "rating": r.rating,
                    "type": r.review_type,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                    "updated_at": r.updated_at.isoformat() if r.updated_at else None,
                })
            _emit(json.dumps(data, indent=2))

        elif format == "markdown":
            _emit(f"# Reviews for: {book.title}\n")
            for r in reviews:
                _emit(f"## {r.title or f'Review #{r.id}'}")
                if r.rating:
                    _emit(f"**Rating:** {'★' * int(r.rating)}{'☆' * (5 - int(r.rating))}")
                _emit(f"**Type:** {r.review_type}")
                _emit(f"**Date:** {r.created_at.strftime('%Y-%m-%d') if r.created_at else 'N/A'}\n")
                _emit(r.content)
                _emit("\n---\n")

        else:  # table format
            console.print(f"\n[bold blue]Reviews for: {safe(book.title)}[/bold blue]\n")

            for r in reviews:
                # Header with ID and type
                header = f"[bold cyan]#{r.id}[/bold cyan] - {safe(r.review_type)}"
                if r.title:
                    header += f" - [bold]{safe(r.title)}[/bold]"
                console.print(header)

                # Rating
                if r.rating:
                    stars = '★' * int(r.rating) + '☆' * (5 - int(r.rating))
                    console.print(f"  Rating: [yellow]{stars}[/yellow]")

                # Date
                if r.created_at:
                    console.print(f"  Date: {r.created_at.strftime('%Y-%m-%d %H:%M')}")

                # Content (truncated if long)
                content_preview = r.content[:200] + "..." if len(r.content) > 200 else r.content
                console.print(f"  [dim]{safe(content_preview, multiline=True)}[/dim]")
                console.print()

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error listing reviews: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@review_app.command(name="show")
def review_show(
    review_id: int = typer.Argument(..., help="Review ID"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
):
    """
    Show the full content of a specific review.

    Example:
        book-memex book review show 1
    """

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        review = lib.get_review(review_id)

        if not review:
            console.print(f"[red]Review {review_id} not found[/red]")
            lib.close()
            raise typer.Exit(code=1)

        book = lib.get_book(review.book_id)
        book_title = book.title if book else f"Book #{review.book_id}"

        console.print(f"\n[bold blue]{safe(review.title or f'Review #{review.id}')}[/bold blue]")
        console.print(f"[dim]For: {safe(book_title)}[/dim]")
        console.print(f"[dim]Type: {safe(review.review_type)}[/dim]")

        if review.rating:
            stars = '★' * int(review.rating) + '☆' * (5 - int(review.rating))
            console.print(f"Rating: [yellow]{stars}[/yellow]")

        console.print(f"Created: {review.created_at.strftime('%Y-%m-%d %H:%M') if review.created_at else 'N/A'}")
        if review.updated_at and review.updated_at != review.created_at:
            console.print(f"Updated: {review.updated_at.strftime('%Y-%m-%d %H:%M')}")

        console.print(f"\n{safe(review.content, multiline=True)}\n")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error showing review: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@review_app.command(name="edit")
def review_edit(
    review_id: int = typer.Argument(..., help="Review ID"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    content: Optional[str] = typer.Option(None, "--content", "-c", help="New review text"),
    title: Optional[str] = typer.Option(None, "--title", "-t", help="New title"),
    rating: Optional[float] = typer.Option(None, "--rating", "-r", help="New rating (1-5)"),
    review_type: Optional[str] = typer.Option(None, "--type", help="New review type"),
):
    """
    Edit an existing review.

    Examples:
        book-memex book review edit 1 --content "Updated thoughts..."
        book-memex book review edit 1 --rating 4 --title "New Title"
    """

    library_path = resolve_library_path(library_path)

    # Check if any update is requested
    if all(v is None for v in [content, title, rating, review_type]):
        console.print("[yellow]No changes specified. Use --content, --title, --rating, or --type[/yellow]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)
        review = lib.get_review(review_id)

        if not review:
            console.print(f"[red]Review {review_id} not found[/red]")
            lib.close()
            raise typer.Exit(code=1)

        # Validate rating
        if rating is not None and not (1 <= rating <= 5):
            console.print("[red]Rating must be between 1 and 5[/red]")
            lib.close()
            raise typer.Exit(code=1)

        # Validate review type
        if review_type is not None:
            valid_types = ['personal', 'summary', 'critique', 'notes']
            if review_type not in valid_types:
                console.print(f"[red]Invalid review type. Use: {', '.join(valid_types)}[/red]")
                lib.close()
                raise typer.Exit(code=1)

        success = lib.update_review(
            review_id=review_id,
            content=content,
            title=title,
            rating=rating,
            review_type=review_type
        )

        if success:
            console.print(f"[green]✓ Updated review #{review_id}[/green]")
        else:
            console.print(f"[red]Failed to update review[/red]")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error editing review: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@review_app.command(name="delete")
def review_delete(
    review_id: int = typer.Argument(..., help="Review ID"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
):
    """
    Delete a review.

    Examples:
        book-memex book review delete 1
        book-memex book review delete 1 --yes  # Skip confirmation
    """

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        review = lib.get_review(review_id)

        if not review:
            console.print(f"[red]Review {review_id} not found[/red]")
            lib.close()
            raise typer.Exit(code=1)

        # Show review info
        console.print(f"\n[bold]Review #{review.id}[/bold]")
        if review.title:
            console.print(f"Title: {safe(review.title)}")
        console.print(f"Type: {safe(review.review_type)}")
        content_preview = review.content[:100] + "..." if len(review.content) > 100 else review.content
        console.print(f"Content: {safe(content_preview, multiline=True)}")

        if not yes:
            confirm = typer.confirm("\nDelete this review?")
            if not confirm:
                console.print("[yellow]Cancelled[/yellow]")
                lib.close()
                return

        success = lib.delete_review(review_id)

        if success:
            console.print(f"[green]✓ Deleted review #{review_id}[/green]")
        else:
            console.print(f"[red]Failed to delete review[/red]")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error deleting review: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@app.command()
def serve(
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (defaults from config)"),
    host: Optional[str] = typer.Option(None, "--host", help="Host to bind to (defaults from config)"),
    port: Optional[int] = typer.Option(None, "--port", help="Port to bind to (defaults from config)"),
    reload: bool = typer.Option(False, "--reload", help="Enable auto-reload for development"),
    no_open: bool = typer.Option(False, "--no-open", help="Don't auto-open browser"),
    allow_remote: bool = typer.Option(
        False,
        "--allow-remote",
        help="Permit binding a non-loopback host. The REST API is UNAUTHENTICATED "
        "and includes destructive routes (delete, file unlink, upload); only use "
        "this on a trusted network.",
    ),
):
    """
    Start the web server for library management.

    Provides a browser-based interface for managing your ebook library.
    Access the interface at http://localhost:8000 (or the specified host/port).

    Configuration:
        Default server settings are loaded from
        $XDG_CONFIG_HOME/book-memex/config.json (falling back to an existing
        ebk config). Command-line options override config file values.
        Use 'book-memex config' to set default library path and server settings.

    Examples:
        # Start server with configured defaults
        book-memex serve

        # Override config for one-time use
        book-memex serve ~/my-library --port 8080

        # Start with auto-reload (development)
        book-memex serve --reload
    """
    from book_memex.config import load_config
    import webbrowser

    # Load config
    config = load_config()

    # Resolve library path
    if library_path is None:
        if config.library.default_path:
            library_path = Path(config.library.default_path)
        else:
            console.print("[red]Error: No library path specified[/red]")
            console.print("[yellow]Either provide a path or set default with:[/yellow]")
            console.print("[yellow]  book-memex config --library-path ~/my-library[/yellow]")
            raise typer.Exit(code=1)

    # serve never creates a library (book-B-B13), and never migrates one: a
    # pending migration is left to `lib migrate`, which snapshots first
    # (book-B review B-R2).
    from .open_guard import (
        MigrationPendingError, NotALibraryError, ensure_library, refuse_if_pending,
    )
    try:
        library_path = ensure_library(library_path)
        refuse_if_pending(library_path)
    except (NotALibraryError, MigrationPendingError) as exc:
        _print_unwrapped(exc)
        raise typer.Exit(code=1)

    # Resolve host and port. An empty host means loopback: uvicorn would bind
    # "" to every interface (book-B-B11).
    from .web_security import is_loopback_host, normalize_bind_host

    server_host = normalize_bind_host(host if host is not None else config.server.host)
    server_port = port if port is not None else config.server.port
    auto_open = config.server.auto_open_browser and not no_open

    # Safety guard: the REST API is unauthenticated and exposes destructive
    # routes (DELETE /api/books with on-disk file unlink, metadata writes,
    # uploads). Binding a non-loopback host puts all of that on the network,
    # so require a conscious opt-in rather than letting a config edit do it
    # silently. CORS does not protect here (it only constrains browsers).
    loopback = is_loopback_host(server_host)
    if not loopback and not allow_remote:
        console.print(
            f"[red]Refusing to bind {safe(repr(server_host))}: the REST API is unauthenticated "
            f"and includes destructive routes (delete, file unlink, upload).[/red]"
        )
        console.print(
            "[yellow]Bind 127.0.0.1 (the default), or pass --allow-remote only on a "
            "trusted network.[/yellow]"
        )
        raise typer.Exit(code=1)
    if not loopback:
        console.print(
            "[yellow]⚠ Bound to a non-loopback host: the unauthenticated REST API "
            "(including DELETE with file unlink) is reachable by any host that can "
            "route to you.[/yellow]"
        )

    try:
        import uvicorn
        from uvicorn.config import LOGGING_CONFIG
    except ImportError:
        console.print("[red]Error: uvicorn is not installed[/red]")
        console.print("[yellow]Install with: pip install 'book-memex[server]'[/yellow]")
        raise typer.Exit(code=1)

    from ._display import terminal_safe_log_config

    # uvicorn's handlers print tracebacks and request lines themselves; the
    # filter cleans each record first (closure D15).
    log_config = terminal_safe_log_config(LOGGING_CONFIG)

    try:
        from . import server as server_module

        console.print(f"[blue]Starting book-memex server...[/blue]")
        console.print(f"[blue]Library: {safe(library_path)}[/blue]")
        console.print(f"[green]Server running at http://{safe(server_host)}:{server_port}[/green]")
        console.print("[dim]Press Ctrl+C to stop[/dim]")

        # Auto-open browser
        if auto_open:
            # Use localhost for browser even if binding to 0.0.0.0
            browser_host = "localhost" if server_host in ("0.0.0.0", "::") else server_host
            url = f"http://{browser_host}:{server_port}"
            console.print(f"[dim]Opening browser to {safe(url)}...[/dim]")
            webbrowser.open(url)

        if reload:
            # uvicorn's reloader re-imports the app in a child process, so it
            # needs an import string plus the launch settings in the
            # environment (book-B-B10).
            os.environ[server_module.ENV_SERVE_LIBRARY] = str(library_path.resolve())
            os.environ[server_module.ENV_SERVE_ALLOW_REMOTE] = "1" if allow_remote else "0"
            os.environ[server_module.ENV_SERVE_HOST] = server_host
            uvicorn.run(
                "book_memex.server:create_app_from_env",
                factory=True,
                host=server_host,
                port=server_port,
                reload=True,
                log_level="info",
                log_config=log_config,
            )
        else:
            app_instance = server_module.create_app(
                library_path, allow_remote=allow_remote, bind_host=server_host
            )
            uvicorn.run(
                app_instance,
                host=server_host,
                port=server_port,
                log_level="info",
                log_config=log_config,
            )

    except KeyboardInterrupt:
        console.print("\n[yellow]Server stopped[/yellow]")
    except Exception as e:
        console.print(f"[red]Error starting server: {safe(e)}[/red]")
        logger.exception("Error details:")
        raise typer.Exit(code=1)


@app.command()
def config(
    show: bool = typer.Option(False, "--show", help="Show current configuration"),
    init: bool = typer.Option(False, "--init", help="Initialize config file with defaults"),
    # Server settings
    set_server_host: Optional[str] = typer.Option(None, "--server-host", help="Set web server host"),
    set_server_port: Optional[int] = typer.Option(None, "--server-port", help="Set web server port"),
    set_auto_open: Optional[bool] = typer.Option(None, "--server-auto-open/--no-server-auto-open", help="Auto-open browser on server start"),
    # Library settings
    set_library_path: Optional[str] = typer.Option(None, "--library-path", help="Set default library path"),
    # CLI settings
    set_verbose: Optional[bool] = typer.Option(None, "--cli-verbose/--no-cli-verbose", help="Enable verbose output by default"),
    set_color: Optional[bool] = typer.Option(None, "--cli-color/--no-cli-color", help="Enable colored output by default"),
):
    """
    View or edit book-memex configuration.

    Configuration is stored at ~/.config/ebk/config.json (or ~/.ebk/config.json).

    Examples:
        # Show current configuration
        book-memex config --show

        # Initialize config file with defaults
        book-memex config --init

        # Set default library path
        book-memex config --library-path ~/my-library

        # Set server to auto-open browser
        book-memex config --server-auto-open --server-host 0.0.0.0

        # Set multiple values
        book-memex config --library-path ~/my-library --server-port 9000
    """
    from book_memex.config import (
        load_config, ensure_config_exists,
        update_config, get_config_path
    )

    # Handle --init
    if init:
        config_path = ensure_config_exists()
        console.print(f"[green]Configuration initialized at {safe(config_path)}[/green]")
        return

    # Check if any settings provided
    has_settings = any([
        set_server_host, set_server_port, set_auto_open is not None,
        set_library_path, set_verbose is not None, set_color is not None
    ])

    # Handle --show or no args (default to show)
    if show or not has_settings:
        config = load_config()
        config_path = get_config_path()

        console.print(f"\n[bold]book-memex Configuration[/bold]")
        console.print(f"[dim]Location: {safe(config_path)}[/dim]\n")

        console.print("[bold cyan]Library Settings:[/bold cyan]")
        if config.library.default_path:
            console.print(f"  Default Path: {safe(config.library.default_path)}")
        else:
            console.print(f"  Default Path: [dim]not set[/dim]")

        console.print("\n[bold cyan]Server Settings:[/bold cyan]")
        console.print(f"  Host:        {safe(config.server.host)}")
        console.print(f"  Port:        {config.server.port}")
        console.print(f"  Auto-open:   {config.server.auto_open_browser}")
        console.print(f"  Page Size:   {config.server.page_size}")

        console.print("\n[bold cyan]CLI Settings:[/bold cyan]")
        console.print(f"  Verbose:     {config.cli.verbose}")
        console.print(f"  Color:       {config.cli.color}")
        console.print(f"  Page Size:   {config.cli.page_size}")

        console.print(f"\n[dim]Edit with: book-memex config --library-path <path> --server-port <port> etc.[/dim]")
        console.print(f"[dim]Or edit directly: {safe(config_path)}[/dim]\n")
        return

    # Handle setting values
    changes = []

    if set_server_host is not None:
        changes.append(f"Server host: {set_server_host}")
    if set_server_port is not None:
        changes.append(f"Server port: {set_server_port}")
    if set_auto_open is not None:
        changes.append(f"Server auto-open: {set_auto_open}")
    if set_library_path is not None:
        changes.append(f"Library path: {set_library_path}")
    if set_verbose is not None:
        changes.append(f"CLI verbose: {set_verbose}")
    if set_color is not None:
        changes.append(f"CLI color: {set_color}")

    if changes:
        console.print("[blue]Updating configuration:[/blue]")
        for change in changes:
            console.print(f"  • {safe(change)}")

        update_config(
            server_host=set_server_host,
            server_port=set_server_port,
            server_auto_open=set_auto_open,
            library_default_path=set_library_path,
            cli_verbose=set_verbose,
            cli_color=set_color,
        )
        console.print("[green]✓ Configuration updated![/green]")
        console.print("[dim]Use 'book-memex config --show' to view current settings[/dim]")


# ============================================================================
# Tag Management Commands
# ============================================================================

@tag_app.command(name="list")
def tag_list(
    library_path: Path = typer.Argument(..., help="Path to library"),
    tag_path: Optional[str] = typer.Option(None, "--tag", "-t", help="List books with specific tag"),
    include_subtags: bool = typer.Option(False, "--subtags", "-s", help="Include books from subtags"),
):
    """
    List all tags or books with a specific tag.

    Examples:
        book-memex tag list ~/my-library              - List all tags
        book-memex tag list ~/my-library -t Work      - List books tagged with "Work"
        book-memex tag list ~/my-library -t Work -s   - Include books from Work/* subtags
    """
    from book_memex.services.tag_service import TagService

    library_path = Path(library_path).expanduser()
    if not library_path.exists():
        console.print(f"[red]Error: Library not found at {safe(library_path)}[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)
        tag_service = TagService(lib.session)

        if tag_path:
            # List books with specific tag
            books = tag_service.get_books_with_tag(tag_path, include_subtags=include_subtags)

            if not books:
                console.print(f"[yellow]No books found with tag '{safe(tag_path)}'[/yellow]")
                lib.close()
                raise typer.Exit(code=0)

            table = Table(title=f"Books with tag '{safe(tag_path)}'", show_header=True, header_style="bold magenta")
            table.add_column("ID", style="cyan", width=6)
            table.add_column("Title", style="white")
            table.add_column("Authors", style="green")

            for book in books:
                authors = ", ".join([a.name for a in book.authors]) if book.authors else "Unknown"
                table.add_row(str(book.id), safe(book.title or "Untitled"), safe(authors))

            console.print(table)
            console.print(f"\n[cyan]Total:[/cyan] {len(books)} books")

        else:
            # List all tags
            tags = tag_service.get_all_tags()

            if not tags:
                console.print("[yellow]No tags found in library[/yellow]")
                lib.close()
                raise typer.Exit(code=0)

            table = Table(title="All Tags", show_header=True, header_style="bold magenta")
            table.add_column("Path", style="cyan")
            table.add_column("Books", style="white", justify="right")
            table.add_column("Subtags", style="green", justify="right")
            table.add_column("Description", style="yellow")

            for tag in tags:
                stats = tag_service.get_tag_stats(tag.path)
                desc = tag.description[:50] + "..." if tag.description and len(tag.description) > 50 else tag.description or ""
                table.add_row(
                    safe(tag.path),
                    str(stats.get('book_count', 0)),
                    str(stats.get('subtag_count', 0)),
                    safe(desc)
                )

            console.print(table)
            console.print(f"\n[cyan]Total:[/cyan] {len(tags)} tags")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error listing tags: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@tag_app.command(name="tree")
def tag_tree(
    library_path: Path = typer.Argument(..., help="Path to library"),
    root: Optional[str] = typer.Option(None, "--root", "-r", help="Root tag to display (default: all)"),
):
    """
    Display hierarchical tag tree.

    Examples:
        book-memex tag tree ~/my-library              - Show all tags as tree
        book-memex tag tree ~/my-library -r Work      - Show Work tag subtree
    """
    from book_memex.services.tag_service import TagService

    library_path = Path(library_path).expanduser()
    if not library_path.exists():
        console.print(f"[red]Error: Library not found at {safe(library_path)}[/red]")
        raise typer.Exit(code=1)

    def print_tree(tag, tag_service, prefix="", is_last=True):
        """Recursively print tag tree."""
        # Tree characters
        connector = "└── " if is_last else "├── "
        extension = "    " if is_last else "│   "

        # Get stats
        stats = tag_service.get_tag_stats(tag.path)
        book_count = stats.get('book_count', 0)

        # Format tag name with book count
        tag_display = f"[cyan]{safe(tag.name)}[/cyan]"
        if book_count > 0:
            tag_display += f" [dim]({book_count} books)[/dim]"

        console.print(f"{prefix}{connector}{tag_display}")

        # Get and print children
        children = tag_service.get_children(tag)
        for i, child in enumerate(children):
            is_last_child = (i == len(children) - 1)
            print_tree(child, tag_service, prefix + extension, is_last_child)

    try:
        lib = open_library(library_path)
        tag_service = TagService(lib.session)

        if root:
            # Display specific subtree
            root_tag = tag_service.get_tag(root)
            if not root_tag:
                console.print(f"[red]Tag '{safe(root)}' not found[/red]")
                lib.close()
                raise typer.Exit(code=1)

            console.print(f"[bold]Tag Tree: {safe(root)}[/bold]\n")
            print_tree(root_tag, tag_service, "", True)

        else:
            # Display entire tree
            root_tags = tag_service.get_root_tags()

            if not root_tags:
                console.print("[yellow]No tags found in library[/yellow]")
                lib.close()
                raise typer.Exit(code=0)

            console.print("[bold]Tag Tree[/bold]\n")
            for i, tag in enumerate(root_tags):
                is_last = (i == len(root_tags) - 1)
                print_tree(tag, tag_service, "", is_last)

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error displaying tag tree: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@tag_app.command(name="add")
def tag_add(
    book_id: int = typer.Argument(..., help="Book ID"),
    tag_path: str = typer.Argument(..., help="Tag path (e.g., 'Work/Project-2024')"),
    library_path: Path = typer.Argument(..., help="Path to library"),
    description: Optional[str] = typer.Option(None, "--description", "-d", help="Tag description (for new tags)"),
    color: Optional[str] = typer.Option(None, "--color", "-c", help="Tag color in hex (e.g., '#FF5733')"),
):
    """
    Add a tag to a book.

    Creates tag hierarchy automatically if it doesn't exist.

    Examples:
        book-memex tag add 42 Work ~/my-library
        book-memex tag add 42 Work/Project-2024 ~/my-library -d "2024 project books"
        book-memex tag add 42 Reading-List ~/my-library -c "#3498db"
    """
    from book_memex.services.tag_service import TagService
    from book_memex.db.models import Book

    library_path = Path(library_path).expanduser()
    if not library_path.exists():
        console.print(f"[red]Error: Library not found at {safe(library_path)}[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)
        tag_service = TagService(lib.session)

        # Get book
        book = lib.session.query(Book).filter_by(id=book_id).first()
        if not book:
            console.print(f"[red]Book {book_id} not found[/red]")
            lib.close()
            raise typer.Exit(code=1)

        # Add tag to book
        tag = tag_service.add_tag_to_book(book, tag_path)

        # Update tag metadata if provided (only for leaf tag)
        if description and tag.description != description:
            tag.description = description
            lib.session.commit()

        if color and tag.color != color:
            tag.color = color
            lib.session.commit()

        console.print(f"[green]✓ Added tag '{safe(tag.path)}' to book {book.id}[/green]")
        if book.title:
            console.print(f"  Book: {safe(book.title)}")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error adding tag: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@tag_app.command(name="remove")
def tag_remove(
    book_id: int = typer.Argument(..., help="Book ID"),
    tag_path: str = typer.Argument(..., help="Tag path (e.g., 'Work/Project-2024')"),
    library_path: Path = typer.Argument(..., help="Path to library"),
):
    """
    Remove a tag from a book.

    Examples:
        book-memex tag remove 42 Work ~/my-library
        book-memex tag remove 42 Work/Project-2024 ~/my-library
    """
    from book_memex.services.tag_service import TagService
    from book_memex.db.models import Book

    library_path = Path(library_path).expanduser()
    if not library_path.exists():
        console.print(f"[red]Error: Library not found at {safe(library_path)}[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)
        tag_service = TagService(lib.session)

        # Get book
        book = lib.session.query(Book).filter_by(id=book_id).first()
        if not book:
            console.print(f"[red]Book {book_id} not found[/red]")
            lib.close()
            raise typer.Exit(code=1)

        # Remove tag from book
        removed = tag_service.remove_tag_from_book(book, tag_path)

        if removed:
            console.print(f"[green]✓ Removed tag '{safe(tag_path)}' from book {book.id}[/green]")
            if book.title:
                console.print(f"  Book: {safe(book.title)}")
        else:
            console.print(f"[yellow]Book {book.id} didn't have tag '{safe(tag_path)}'[/yellow]")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error removing tag: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@tag_app.command(name="rename")
def tag_rename(
    old_path: str = typer.Argument(..., help="Current tag path"),
    new_path: str = typer.Argument(..., help="New tag path"),
    library_path: Path = typer.Argument(..., help="Path to library"),
):
    """
    Rename a tag and update all descendant paths.

    Examples:
        book-memex tag rename Work Archive ~/my-library
        book-memex tag rename Work/Old Work/Completed ~/my-library
    """
    from book_memex.services.tag_service import TagService

    library_path = Path(library_path).expanduser()
    if not library_path.exists():
        console.print(f"[red]Error: Library not found at {safe(library_path)}[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)
        tag_service = TagService(lib.session)

        # Get tag stats before rename
        old_tag = tag_service.get_tag(old_path)
        if not old_tag:
            console.print(f"[red]Tag '{safe(old_path)}' not found[/red]")
            lib.close()
            raise typer.Exit(code=1)

        stats = tag_service.get_tag_stats(old_path)
        book_count = stats.get('book_count', 0)
        subtag_count = stats.get('subtag_count', 0)

        # Rename tag
        tag = tag_service.rename_tag(old_path, new_path)

        console.print(f"[green]✓ Renamed tag '{safe(old_path)}' → '{safe(new_path)}'[/green]")
        if book_count > 0:
            console.print(f"  Books: {book_count}")
        if subtag_count > 0:
            console.print(f"  Subtags updated: {subtag_count}")

        lib.close()

    except ValueError as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error renaming tag: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@tag_app.command(name="delete")
def tag_delete(
    tag_path: str = typer.Argument(..., help="Tag path to delete"),
    library_path: Path = typer.Argument(..., help="Path to library"),
    recursive: bool = typer.Option(False, "--recursive", "-r", help="Delete tag and all children"),
    force: bool = typer.Option(False, "--force", "-f", help="Skip confirmation prompt"),
):
    """
    Delete a tag.

    Examples:
        book-memex tag delete OldTag ~/my-library
        book-memex tag delete OldProject ~/my-library -r     - Delete with children
        book-memex tag delete Archive ~/my-library -r -f     - Delete without confirmation
    """
    from book_memex.services.tag_service import TagService

    library_path = Path(library_path).expanduser()
    if not library_path.exists():
        console.print(f"[red]Error: Library not found at {safe(library_path)}[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)
        tag_service = TagService(lib.session)

        # Get tag stats
        tag = tag_service.get_tag(tag_path)
        if not tag:
            console.print(f"[red]Tag '{safe(tag_path)}' not found[/red]")
            lib.close()
            raise typer.Exit(code=1)

        stats = tag_service.get_tag_stats(tag_path)
        book_count = stats.get('book_count', 0)
        subtag_count = stats.get('subtag_count', 0)

        # Confirm deletion if not forced
        if not force:
            console.print(f"[yellow]About to delete tag:[/yellow] {safe(tag_path)}")
            if book_count > 0:
                console.print(f"  Books: {book_count}")
            if subtag_count > 0:
                console.print(f"  Subtags: {subtag_count}")
                if not recursive:
                    console.print(f"[red]Error: Tag has {subtag_count} children. Use -r to delete recursively.[/red]")
                    lib.close()
                    raise typer.Exit(code=1)

            if not Confirm.ask("Are you sure?"):
                console.print("[cyan]Cancelled[/cyan]")
                lib.close()
                raise typer.Exit(code=0)

        # Delete tag
        deleted = tag_service.delete_tag(tag_path, delete_children=recursive)

        if deleted:
            console.print(f"[green]✓ Deleted tag '{safe(tag_path)}'[/green]")
        else:
            console.print(f"[yellow]Tag '{safe(tag_path)}' not found[/yellow]")

        lib.close()

    except ValueError as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        console.print(f"[yellow]Hint: Use -r flag to delete tag with children[/yellow]")
        raise typer.Exit(code=1)
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error deleting tag: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@tag_app.command(name="stats")
def tag_stats(
    library_path: Path = typer.Argument(..., help="Path to library"),
    tag_path: Optional[str] = typer.Option(None, "--tag", "-t", help="Specific tag to show stats for"),
):
    """
    Show tag statistics.

    Examples:
        book-memex tag stats ~/my-library              - Overall tag statistics
        book-memex tag stats ~/my-library -t Work      - Stats for specific tag
    """
    from book_memex.services.tag_service import TagService
    from book_memex.db.models import Tag

    library_path = Path(library_path).expanduser()
    if not library_path.exists():
        console.print(f"[red]Error: Library not found at {safe(library_path)}[/red]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)
        tag_service = TagService(lib.session)

        if tag_path:
            # Show stats for specific tag
            tag = tag_service.get_tag(tag_path)
            if not tag:
                console.print(f"[red]Tag '{safe(tag_path)}' not found[/red]")
                lib.close()
                raise typer.Exit(code=1)

            stats = tag_service.get_tag_stats(tag_path)

            console.print(f"[bold cyan]Tag Statistics: {safe(tag_path)}[/bold cyan]\n")
            console.print(f"Name:        {safe(tag.name)}")
            console.print(f"Path:        {safe(tag.path)}")
            console.print(f"Depth:       {stats.get('depth', 0)}")
            console.print(f"Books:       {stats.get('book_count', 0)}")
            console.print(f"Subtags:     {stats.get('subtag_count', 0)}")

            if tag.description:
                console.print(f"Description: {safe(tag.description)}")

            if tag.color:
                console.print(f"Color:       {safe(tag.color)}")

            if stats.get('created_at'):
                console.print(f"Created:     {safe(stats['created_at'])}")

        else:
            # Show overall statistics
            total_tags = lib.session.query(Tag).count()
            root_tags = len(tag_service.get_root_tags())

            # Count tagged books
            from book_memex.db.models import book_tags
            tagged_books = lib.session.query(book_tags.c.book_id).distinct().count()

            console.print("[bold cyan]Tag Statistics[/bold cyan]\n")
            console.print(f"Total tags:    {total_tags}")
            console.print(f"Root tags:     {root_tags}")
            console.print(f"Tagged books:  {tagged_books}")

            if total_tags > 0:
                # Find most popular tags
                all_tags = tag_service.get_all_tags()
                tags_with_counts = [(tag, len(tag.books)) for tag in all_tags]
                tags_with_counts.sort(key=lambda x: x[1], reverse=True)

                console.print("\n[bold]Most Popular Tags:[/bold]")
                for tag, count in tags_with_counts[:10]:
                    if count > 0:
                        console.print(f"  {safe(tag.path):<40} {count:>3} books")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error getting tag statistics: {safe(e)}[/red]")
        raise typer.Exit(code=1)


# ============================================================================
# Queue Commands
# ============================================================================

@queue_app.command(name="list")
def queue_list(
    library_path: Optional[Path] = typer.Argument(None, help="Path to library"),
):
    """
    Show the current reading queue.

    Examples:
        book-memex queue list
        book-memex queue list ~/my-library
    """

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        queue = lib.get_reading_queue()

        if not queue:
            console.print("[yellow]Reading queue is empty[/yellow]")
            console.print("Add books with: book-memex queue add <book_id>")
            lib.close()
            return

        table = Table(title="Reading Queue", show_header=True)
        table.add_column("#", style="cyan", width=4)
        table.add_column("ID", style="dim", width=6)
        table.add_column("Title", style="green")
        table.add_column("Authors")
        table.add_column("Progress", width=10)

        for book in queue:
            progress = ""
            if book.personal:
                if book.personal.reading_progress:
                    progress = f"{book.personal.reading_progress}%"
                if book.personal.reading_status == "reading":
                    progress = f"📖 {progress}" if progress else "📖"

            table.add_row(
                str(book.personal.queue_position),
                str(book.id),
                safe(book.title[:50] + "..." if len(book.title) > 50 else book.title),
                safe(", ".join(a.name for a in book.authors[:2]) or "-"),
                progress
            )

        console.print(table)
        console.print(f"\n[dim]{len(queue)} book(s) in queue[/dim]")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@queue_app.command(name="add")
def queue_add(
    book_id: int = typer.Argument(..., help="Book ID to add"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library"),
    position: Optional[int] = typer.Option(None, "--position", "-p", help="Position (1=top)"),
):
    """
    Add a book to the reading queue.

    Examples:
        book-memex queue add 42                    # Add to end of queue
        book-memex queue add 42 --position 1       # Add to top of queue
        book-memex queue add 42 -p 3               # Add at position 3
    """

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        book = lib.get_book(book_id)

        if not book:
            console.print(f"[red]Book {book_id} not found[/red]")
            lib.close()
            raise typer.Exit(code=1)

        lib.add_to_queue(book_id, position)

        pos = position or len(lib.get_reading_queue())
        console.print(f"[green]✓ Added to queue at #{pos}: '{safe(book.title)}'[/green]")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@queue_app.command(name="remove")
def queue_remove(
    book_id: int = typer.Argument(..., help="Book ID to remove"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library"),
):
    """
    Remove a book from the reading queue.

    Examples:
        book-memex queue remove 42
    """

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        book = lib.get_book(book_id)

        if not book:
            console.print(f"[red]Book {book_id} not found[/red]")
            lib.close()
            raise typer.Exit(code=1)

        lib.remove_from_queue(book_id)
        console.print(f"[green]✓ Removed from queue: '{safe(book.title)}'[/green]")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@queue_app.command(name="move")
def queue_move(
    book_id: int = typer.Argument(..., help="Book ID to move"),
    position: int = typer.Argument(..., help="New position (1=top)"),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library"),
):
    """
    Move a book to a different position in the queue.

    Examples:
        book-memex queue move 42 1         # Move to top
        book-memex queue move 42 3         # Move to position 3
    """

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        book = lib.get_book(book_id)

        if not book:
            console.print(f"[red]Book {book_id} not found[/red]")
            lib.close()
            raise typer.Exit(code=1)

        lib.reorder_queue(book_id, position)
        console.print(f"[green]✓ Moved '{safe(book.title)}' to position #{position}[/green]")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@queue_app.command(name="clear")
def queue_clear(
    library_path: Optional[Path] = typer.Argument(None, help="Path to library"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
):
    """
    Clear all books from the reading queue.

    Examples:
        book-memex queue clear
        book-memex queue clear --yes
    """

    library_path = resolve_library_path(library_path)

    if not yes:
        confirm = typer.confirm("Clear the entire reading queue?")
        if not confirm:
            console.print("[yellow]Cancelled[/yellow]")
            raise typer.Exit()

    try:
        lib = open_library(library_path)
        lib.clear_queue()
        console.print("[green]✓ Reading queue cleared[/green]")
        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@queue_app.command(name="next")
def queue_next(
    library_path: Optional[Path] = typer.Argument(None, help="Path to library"),
):
    """
    Show the next book in the reading queue.

    Examples:
        book-memex queue next
    """

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        queue = lib.get_reading_queue()

        if not queue:
            console.print("[yellow]Reading queue is empty[/yellow]")
            lib.close()
            return

        book = queue[0]
        console.print(f"\n[bold cyan]Up Next:[/bold cyan]")
        console.print(f"  [green]{safe(book.title)}[/green]")
        if book.authors:
            console.print(f"  by {safe(', '.join(a.name for a in book.authors))}")
        if book.personal and book.personal.reading_progress:
            console.print(f"  Progress: {book.personal.reading_progress}%")
        console.print(f"\n  [dim]Book ID: {book.id}[/dim]")

        if len(queue) > 1:
            console.print(f"\n[dim]{len(queue) - 1} more book(s) in queue[/dim]")

        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)


# ============================================================================
# View Commands - Composable, named subsets of the library
# ============================================================================

@view_app.command(name="create")
def view_create(
    name: str = typer.Argument(..., help="Name for the view"),
    library_path: Optional[Path] = typer.Option(None, "--library", "-L", help="Path to library"),
    description: Optional[str] = typer.Option(None, "--description", "-d", help="View description"),
    subject: Optional[str] = typer.Option(None, "--subject", "-s", help="Filter by subject"),
    author: Optional[str] = typer.Option(None, "--author", "-a", help="Filter by author"),
    language: Optional[str] = typer.Option(None, "--language", "-l", help="Filter by language"),
    favorite: Optional[bool] = typer.Option(None, "--favorite", "-f", help="Filter by favorite"),
    status: Optional[str] = typer.Option(None, "--status", "-S", help="Filter by reading status"),
    rating_gte: Optional[int] = typer.Option(None, "--rating-gte", help="Filter by rating >= value"),
    definition_file: Optional[Path] = typer.Option(None, "--from-file", help="Load definition from YAML file"),
    sql_query: Optional[str] = typer.Option(None, "--sql", help="SQL query returning book IDs (SELECT only)"),
):
    """
    Create a new view.

    Views are named, composable subsets of your library. Create views from
    simple filters, SQL queries, or complex YAML definitions.

    Examples:
        book-memex view create favorites --favorite
        book-memex view create programming --subject programming
        book-memex view create top-rated --rating-gte 4 --description "My best books"
        book-memex view create complex --from-file my-view.yaml
        book-memex view create english --sql "SELECT id FROM books WHERE language = 'en'"
    """
    from .views import ViewService

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        svc = ViewService(lib.session)

        if definition_file:
            view = svc.import_file(definition_file)
            # Override name if different
            if view.name != name:
                svc.rename(view.name, name)
            if description:
                svc.update(name, description=description)
        elif sql_query:
            # SQL-based view
            definition = {
                'select': {'sql': sql_query},
                'order': {'by': 'title'}
            }
            view = svc.create(name, definition=definition, description=description)
        else:
            # Build definition from filters
            filter_pred = {}
            if subject:
                filter_pred['subject'] = subject
            if author:
                filter_pred['author'] = author
            if language:
                filter_pred['language'] = language
            if favorite is not None:
                filter_pred['favorite'] = favorite
            if status:
                filter_pred['reading_status'] = status
            if rating_gte:
                filter_pred['rating'] = {'gte': rating_gte}

            definition = {'select': {'filter': filter_pred}} if filter_pred else {'select': 'all'}
            definition['order'] = {'by': 'title'}

            view = svc.create(name, definition=definition, description=description)

        # Show count
        count = svc.count(name)
        console.print(f"[green]✓ Created view '{safe(name)}' ({count} books)[/green]")

        lib.close()

    except ValueError as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@view_app.command(name="list")
def view_list(
    library_path: Optional[Path] = typer.Option(None, "--library", "-L", help="Path to library"),
    include_builtin: bool = typer.Option(True, "--builtin/--no-builtin", help="Include built-in views"),
):
    """
    List all views.

    Shows both user-defined views and built-in virtual views.

    Examples:
        book-memex view list
        book-memex view list --no-builtin
    """
    from .views import ViewService

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        svc = ViewService(lib.session)

        views = svc.list(include_builtin=include_builtin)

        if not views:
            console.print("[yellow]No views defined[/yellow]")
            lib.close()
            return

        table = Table(title="Views")
        table.add_column("Name", style="cyan")
        table.add_column("Description", style="white")
        table.add_column("Books", justify="right", style="green")
        table.add_column("Type", style="dim")

        for v in views:
            count = v.get('count')
            count_str = str(count) if count is not None else "-"
            view_type = "built-in" if v.get('builtin') else "user"
            table.add_row(safe(v['name']), safe(v.get('description') or ''), count_str, view_type)

        console.print(table)
        lib.close()

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@view_app.command(name="show")
def view_show(
    name: str = typer.Argument(..., help="View name"),
    library_path: Optional[Path] = typer.Option(None, "--library", "-L", help="Path to library"),
    limit: int = typer.Option(20, "--limit", "-n", help="Maximum books to show"),
    show_definition: bool = typer.Option(False, "--definition", help="Show YAML definition"),
):
    """
    Show books in a view.

    Examples:
        book-memex view show favorites
        book-memex view show programming --limit 50
        book-memex view show my-view --definition
    """
    from .views import ViewService

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        svc = ViewService(lib.session)

        if show_definition:
            yaml_content = svc.export_yaml(name)
            console.print(f"[bold cyan]View: {safe(name)}[/bold cyan]\n")
            console.print(safe(yaml_content, multiline=True))
            lib.close()
            return

        books = svc.evaluate(name)

        if not books:
            console.print(f"[yellow]View '{safe(name)}' is empty[/yellow]")
            lib.close()
            return

        console.print(f"[bold cyan]View: {safe(name)}[/bold cyan] ({len(books)} books)\n")

        table = Table()
        table.add_column("ID", style="dim", justify="right")
        table.add_column("Title", style="green")
        table.add_column("Authors", style="cyan")
        table.add_column("Modified", style="yellow", justify="center")

        for tb in books[:limit]:
            authors = ", ".join(a.name for a in tb.authors[:2])
            if len(tb.authors) > 2:
                authors += f" +{len(tb.authors) - 2}"

            # Mark overridden books
            modified = "*" if tb.title_override or tb.description_override else ""

            table.add_row(str(tb.id), safe(tb.title[:60]), safe(authors), modified)

        console.print(table)

        if len(books) > limit:
            console.print(f"\n[dim]... and {len(books) - limit} more books[/dim]")

        lib.close()

    except ValueError as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@view_app.command(name="delete")
def view_delete(
    name: str = typer.Argument(..., help="View name"),
    library_path: Optional[Path] = typer.Option(None, "--library", "-L", help="Path to library"),
    force: bool = typer.Option(False, "--force", "-f", help="Skip confirmation"),
):
    """
    Delete a view.

    Examples:
        book-memex view delete old-view
        book-memex view delete old-view --force
    """
    from .views import ViewService

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        svc = ViewService(lib.session)

        view = svc.get(name)
        if not view:
            console.print(f"[red]View '{safe(name)}' not found[/red]")
            lib.close()
            raise typer.Exit(code=1)

        if not force:
            if not Confirm.ask(f"Delete view '{safe(name)}'?"):
                console.print("[yellow]Cancelled[/yellow]")
                lib.close()
                return

        svc.delete(name)
        console.print(f"[green]✓ Deleted view '{safe(name)}'[/green]")
        lib.close()

    except ValueError as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@view_app.command(name="add")
def view_add(
    name: str = typer.Argument(..., help="View name"),
    book_id: int = typer.Argument(..., help="Book ID to add"),
    library_path: Optional[Path] = typer.Option(None, "--library", "-L", help="Path to library"),
):
    """
    Add a book to a view.

    Examples:
        book-memex view add favorites 42
        book-memex view add my-collection 17
    """
    from .views import ViewService

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        svc = ViewService(lib.session)

        svc.add_book(name, book_id)
        console.print(f"[green]✓ Added book {book_id} to view '{safe(name)}'[/green]")
        lib.close()

    except ValueError as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@view_app.command(name="remove")
def view_remove(
    name: str = typer.Argument(..., help="View name"),
    book_id: int = typer.Argument(..., help="Book ID to remove"),
    library_path: Optional[Path] = typer.Option(None, "--library", "-L", help="Path to library"),
):
    """
    Remove a book from a view.

    Examples:
        book-memex view remove favorites 42
    """
    from .views import ViewService

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        svc = ViewService(lib.session)

        svc.remove_book(name, book_id)
        console.print(f"[green]✓ Removed book {book_id} from view '{safe(name)}'[/green]")
        lib.close()

    except ValueError as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@view_app.command(name="set")
def view_set(
    name: str = typer.Argument(..., help="View name"),
    book_id: int = typer.Argument(..., help="Book ID"),
    library_path: Optional[Path] = typer.Option(None, "--library", "-L", help="Path to library"),
    title: Optional[str] = typer.Option(None, "--title", "-t", help="Override title"),
    description: Optional[str] = typer.Option(None, "--description", "-d", help="Override description"),
    position: Optional[int] = typer.Option(None, "--position", "-p", help="Custom position for ordering"),
):
    """
    Set metadata overrides for a book within a view.

    Overrides are view-specific and non-destructive - the original
    book metadata is unchanged.

    Examples:
        book-memex view set my-view 42 --title "Better Title"
        book-memex view set my-view 42 --description "My notes about this book"
        book-memex view set my-view 42 --position 1
    """
    from .views import ViewService

    library_path = resolve_library_path(library_path)

    if not any([title, description, position is not None]):
        console.print("[yellow]No overrides specified. Use --title, --description, or --position[/yellow]")
        raise typer.Exit(code=1)

    try:
        lib = open_library(library_path)
        svc = ViewService(lib.session)

        svc.set_override(name, book_id, title=title, description=description, position=position)
        console.print(f"[green]✓ Set override for book {book_id} in view '{safe(name)}'[/green]")
        lib.close()

    except ValueError as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@view_app.command(name="unset")
def view_unset(
    name: str = typer.Argument(..., help="View name"),
    book_id: int = typer.Argument(..., help="Book ID"),
    library_path: Optional[Path] = typer.Option(None, "--library", "-L", help="Path to library"),
    field: Optional[str] = typer.Option(None, "--field", "-f", help="Specific field to unset (title, description, position)"),
):
    """
    Remove overrides for a book within a view.

    Examples:
        book-memex view unset my-view 42                    # Remove all overrides
        book-memex view unset my-view 42 --field title     # Remove only title override
    """
    from .views import ViewService

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        svc = ViewService(lib.session)

        if svc.unset_override(name, book_id, field=field):
            console.print(f"[green]✓ Removed override for book {book_id} in view '{safe(name)}'[/green]")
        else:
            console.print(f"[yellow]No override found for book {book_id} in view '{safe(name)}'[/yellow]")
        lib.close()

    except ValueError as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@view_app.command(name="export")
def view_export(
    name: str = typer.Argument(..., help="View name"),
    library_path: Optional[Path] = typer.Option(None, "--library", "-L", help="Path to library"),
    output: Optional[Path] = typer.Option(None, "--output", "-o", help="Output file path"),
):
    """
    Export a view definition to YAML.

    Examples:
        book-memex view export my-view                     # Print to stdout
        book-memex view export my-view -o my-view.yaml    # Save to file
    """
    from .views import ViewService

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        svc = ViewService(lib.session)

        yaml_content = svc.export_yaml(name)

        if output:
            svc.export_file(name, output)
            console.print(f"[green]✓ Exported view '{safe(name)}' to {safe(output)}[/green]")
        else:
            _emit(yaml_content, end="")

        lib.close()

    except ValueError as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@view_app.command(name="import")
def view_import(
    file_path: Path = typer.Argument(..., help="YAML file to import"),
    library_path: Optional[Path] = typer.Option(None, "--library", "-L", help="Path to library"),
    overwrite: bool = typer.Option(False, "--overwrite", help="Overwrite existing view"),
):
    """
    Import a view definition from YAML.

    Examples:
        book-memex view import my-view.yaml
        book-memex view import my-view.yaml --overwrite
    """
    from .views import ViewService

    library_path = resolve_library_path(library_path)

    try:
        lib = open_library(library_path)
        svc = ViewService(lib.session)

        view = svc.import_file(file_path, overwrite=overwrite)
        count = svc.count(view.name)
        console.print(f"[green]✓ Imported view '{safe(view.name)}' ({count} books)[/green]")
        lib.close()

    except ValueError as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@view_app.command(name="edit")
def view_edit(
    name: str = typer.Argument(..., help="View name"),
    library_path: Optional[Path] = typer.Option(None, "--library", "-L", help="Path to library"),
):
    """
    Edit a view definition in your default editor.

    Opens the view's YAML definition in $EDITOR for editing.

    Examples:
        book-memex view edit my-view
    """
    import tempfile
    import subprocess

    from .views import ViewService

    library_path = resolve_library_path(library_path)

    editor = os.environ.get('EDITOR', 'nano')

    try:
        lib = open_library(library_path)
        svc = ViewService(lib.session)

        # Export current definition
        yaml_content = svc.export_yaml(name)

        # Create temp file
        with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False) as f:
            f.write(yaml_content)
            temp_path = f.name

        # Open in editor
        result = subprocess.run([editor, temp_path])

        if result.returncode != 0:
            console.print(f"[red]Editor exited with error[/red]")
            os.unlink(temp_path)
            lib.close()
            raise typer.Exit(code=1)

        # Read edited content
        with open(temp_path) as f:
            new_content = f.read()

        os.unlink(temp_path)

        # Import if changed
        if new_content != yaml_content:
            svc.import_yaml(new_content, overwrite=True)
            count = svc.count(name)
            console.print(f"[green]✓ Updated view '{safe(name)}' ({count} books)[/green]")
        else:
            console.print("[yellow]No changes made[/yellow]")

        lib.close()

    except ValueError as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error: {safe(e)}[/red]")
        raise typer.Exit(code=1)


@app.command("extract")
def extract_cmd(
    book_id: int = typer.Argument(..., help="Book ID to extract content for"),
    library_path: Optional[Path] = typer.Option(
        None, "--library-path", "-L", help="Library directory"
    ),
):
    """Run the segment extractor on a single book's primary file."""
    from book_memex.db.models import Book

    lib = open_library(resolve_library_path(library_path))
    try:
        book = lib.session.get(Book, book_id)
        if book is None:
            typer.echo(f"Book {book_id} not found", err=True)
            raise typer.Exit(code=1)
        pf = book.primary_file
        if pf is None:
            typer.echo(f"Book {book_id} has no files", err=True)
            raise typer.Exit(code=1)
        from book_memex.services.content_indexer import ContentIndexer
        indexer = ContentIndexer(lib.session, library_path=lib.library_path)
        result = indexer.index_file(pf)
        _emit(
            f"status={result.status} "
            f"segments_written={result.segments_written} "
            f"extractor_version={result.extractor_version}"
        )
    finally:
        lib.close()


@app.command("reindex-content")
def reindex_content_cmd(
    book_id: Optional[int] = typer.Option(None, "--book", help="Specific book ID"),
    all_books: bool = typer.Option(False, "--all", help="Reindex every book"),
    library_path: Optional[Path] = typer.Option(
        None, "--library-path", "-L", help="Library directory"
    ),
):
    """Re-extract segment content for one book or the whole library."""
    if not book_id and not all_books:
        typer.echo("error: specify --book <id> or --all", err=True)
        raise typer.Exit(code=2)

    from book_memex.db.models import Book

    lib = open_library(resolve_library_path(library_path))
    try:
        from book_memex.services.content_indexer import ContentIndexer
        indexer = ContentIndexer(lib.session, library_path=lib.library_path)

        if all_books:
            books_iter = lib.session.query(Book).all()
        else:
            b = lib.session.get(Book, book_id)
            if b is None:
                typer.echo(f"Book {book_id} not found", err=True)
                raise typer.Exit(code=1)
            books_iter = [b]

        books_processed = 0
        segments_written = 0
        for book in books_iter:
            # Every live file, every format (book-A-B18), in a stable order.
            results = indexer.index_book(book)
            if not results:
                continue
            books_processed += 1
            segments_written += sum(r.segments_written for r in results)

        _emit(
            f"books_processed={books_processed} segments_written={segments_written}"
        )
    finally:
        lib.close()


@app.command("reindex-metadata")
def reindex_metadata_cmd(
    book_id: Optional[int] = typer.Option(None, "--book", help="Specific book ID"),
    all_books: bool = typer.Option(False, "--all", help="Reindex every book"),
    library_path: Optional[Path] = typer.Option(
        None, "--library-path", "-L", help="Library directory"
    ),
):
    """Rebuild the books_fts metadata index (title/description) for one book
    or the whole library. Repairs drift left by older edits, and indexes
    books that were imported without text extraction."""
    if not book_id and not all_books:
        typer.echo("error: specify --book <id> or --all", err=True)
        raise typer.Exit(code=2)

    from book_memex.db.models import Book
    from book_memex.services.text_extraction import reindex_book_metadata

    lib = open_library(resolve_library_path(library_path))
    try:
        if all_books:
            ids = [b.id for b in lib.session.query(Book).all()]
        else:
            if lib.session.get(Book, book_id) is None:
                typer.echo(f"Book {book_id} not found", err=True)
                raise typer.Exit(code=1)
            ids = [book_id]

        for bid in ids:
            reindex_book_metadata(lib.session, bid)
        lib.session.commit()
        _emit(f"books_reindexed={len(ids)}")
    finally:
        lib.close()


_RECORD_URI_HELP = (
    "URI of a book, note or reading session: book-memex://book/<unique_id>, "
    "book-memex://marginalia/<uuid> or book-memex://reading/<uuid>"
)


def _open_record(lib, uri: str, json_out: bool):
    """Parse *uri* and look its record up (archived records too).

    Exits 2 for a malformed URI and 1 for a record that does not exist. The
    URI is echoed with ``repr`` and never pasted into a suggested command
    (closure D13)."""
    from .core.uri import InvalidUriError, parse_uri
    from .mcp import tools as T

    try:
        parsed = parse_uri(uri)
    except InvalidUriError as exc:
        _print_unwrapped(f"{exc}. Expected {_RECORD_URI_HELP}.", out=err_console)
        raise typer.Exit(code=2) from None
    obj = T._lookup(lib.session, parsed.kind, parsed.id)
    if obj is None:
        if json_out:
            _emit(json.dumps({"status": "not_found", "uri": uri}))
        else:
            _print_unwrapped(f"no record with URI {uri!r}", out=err_console)
        raise typer.Exit(code=1)
    return parsed, obj


@app.command("archive")
def archive_record_cmd(
    uri: str = typer.Argument(..., help=_RECORD_URI_HELP),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    hard: bool = typer.Option(
        False, "--hard",
        help="Delete permanently instead (irreversible; writes a tombstone). "
             "A book's files stay on disk; `book delete --delete-files` removes them.",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation for --hard"),
    json_out: bool = typer.Option(False, "--json", help="Print the result as JSON"),
):
    """Archive (soft-delete) any record by URI, or --hard to delete it.

    The CLI twin of the MCP tool archive_record (contract C18). An archived
    record is hidden from default reads, still resolves, and `restore`
    brings it back; archiving keeps the first archive time. --hard removes
    the rows and records a tombstone, so the federation drops the record.
    This is the CLI's hard delete for notes and reading sessions, which the
    MCP server refuses unless BOOK_MEMEX_MCP_HARD_DELETE=1.

    Examples:
        book-memex archive book-memex://marginalia/<uuid>
        book-memex archive --hard book-memex://reading/<uuid> -y
    """
    from .mcp import tools as T

    lib = open_library(resolve_library_path(library_path, out=err_console))
    try:
        parsed, obj = _open_record(lib, uri, json_out)
        survivor = T.merged_into(parsed, obj) if hard else None
        if survivor is not None:
            # Before the prompt: with -y nothing else would show the redirect.
            _print_unwrapped(T.alias_hard_delete_refusal(survivor), out=err_console)
            raise typer.Exit(code=1)
        if hard and not yes:
            if not Confirm.ask(
                f"Permanently delete this {parsed.kind} ({safe(obj.uri)})? "
                "It cannot be restored"
            ):
                err_console.print("[dim]Cancelled[/dim]")
                raise typer.Exit(code=1)
        result = T.archive_record_impl(lib.session, uri=uri, hard=hard, allow_hard=True)
        if json_out:
            _emit(json.dumps(result))
        elif hard:
            _print_unwrapped(f"Deleted {result['uri']}", style="green", prefix="")
        else:
            _print_unwrapped(
                f"Archived {result['uri']} (archived_at {result['archived_at']}); "
                "undo with `book-memex restore <uri>`",
                style="green", prefix="",
            )
    finally:
        lib.close()


@app.command("restore")
def restore_record_cmd(
    uri: str = typer.Argument(..., help=_RECORD_URI_HELP),
    library_path: Optional[Path] = typer.Argument(None, help="Path to library (uses config default if not specified)"),
    json_out: bool = typer.Option(False, "--json", help="Print the result as JSON"),
):
    """Restore an archived book, note or reading session by URI.

    The CLI twin of the MCP tool restore_record. Restoring a live record
    changes nothing. (Restoring a library backup is `lib restore`.)
    """
    from .mcp import tools as T

    lib = open_library(resolve_library_path(library_path, out=err_console))
    try:
        _open_record(lib, uri, json_out)
        result = T.restore_record_impl(lib.session, uri=uri)
        if json_out:
            _emit(json.dumps(result))
        else:
            _print_unwrapped(f"Restored {result['uri']}", style="green", prefix="")
    finally:
        lib.close()


def _run_mcp(library_path: Optional[Path]) -> None:
    """Shared body of ``mcp`` and its alias ``mcp-serve``.

    stdout is the JSON-RPC channel, so every message here goes to stderr. The
    library must exist (nothing is created). A pending schema migration is
    refused, not applied: the snapshot that must precede it takes minutes on
    a large library, far past the federation's startup timeout, so the
    person runs ``book-memex lib migrate`` once instead (book-B review B-R2).
    """
    from .open_guard import (
        MigrationPendingError, NotALibraryError, ensure_library, refuse_if_pending,
    )

    resolved_path = resolve_library_path(library_path, out=err_console)
    try:
        ensure_library(resolved_path)
        refuse_if_pending(resolved_path)
    except (NotALibraryError, MigrationPendingError) as exc:
        _print_unwrapped(exc, style="")
        raise typer.Exit(code=1)
    try:
        from book_memex.mcp.server import run_server
    except ImportError:
        err_console.print("MCP dependencies not installed. Run: pip install 'book-memex[mcp]'")
        raise typer.Exit(code=1)
    try:
        # run_server re-checks through Library.open(create=False,
        # migrate=False): the library could vanish, or a migration appear,
        # between the probe above and the open.
        run_server(resolved_path)
    except (NotALibraryError, MigrationPendingError) as exc:
        _print_unwrapped(exc, style="")
        raise typer.Exit(code=1) from None


@app.command("mcp")
def mcp_cmd(
    library_path: Optional[Path] = typer.Argument(None, help="Path to library directory (uses config default if not specified)"),
):
    """Start the stdio MCP server (the workspace's `<archive> mcp`)."""
    _run_mcp(library_path)


@app.command("mcp-serve")
def mcp_serve(
    library_path: Optional[Path] = typer.Argument(None, help="Path to library directory (uses config default if not specified)"),
):
    """Alias of `mcp` (the name federation configs used before 2026-12)."""
    _run_mcp(library_path)


def run() -> None:
    """The console-script entry point (``book-memex``; ``ebk`` through its shim).

    Typer replaces ``sys.excepthook`` on every call, and its hook prints an
    uncaught exception, message included, through a console of its own:
    raw, so an exception text holding archive values could drive the
    terminal (closure D15, review F1). The exception is caught here instead
    and printed through the hardened traceback console, short and without
    locals, as Typer's defaults had it; the exit status stays 1.
    """
    try:
        app()
    except Exception:
        _traceback_console.print_exception(suppress=[click, typer], word_wrap=True)
        raise SystemExit(1)


if __name__ == "__main__":
    run()
