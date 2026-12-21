# CLAUDE.md

Developer guide for `book-memex`, the ebook archive in the `*-memex` ecosystem (`book-memex://` URIs).

## Overview

Manages an ebook library (files, metadata, per-segment text extraction, FTS5 search), marginalia (highlights and notes), and reading sessions in SQLAlchemy + SQLite. Provides a Typer CLI, fluent Python API (`Library`), FastAPI web server with browser EPUB/PDF reader, canonical v2 MCP server, and exporters (Arkiv, HTML/HTML-app, OPDS, echo, etc.).

## Commands

```bash
pip install -e ".[dev]"

pytest                                  # Full suite
pytest tests/test_mcp_contract_v2.py -v # Single file
make lint                               # ruff, mypy
make format                             # black, ruff

book-memex lib init|migrate|repair-content|journal-mode|backup|restore|check <lib>
book-memex import add|folder|calibre|isbn|url|opds|arkiv ...
book-memex export json|csv|html|html-app|opds|goodreads|calibre|arkiv|echo ...
book-memex query search|list|stats|sql ...
book-memex book info|status|progress|rate|favorite|tag|edit|delete|restore|merge|purge ...
book-memex note add|list|extract|export ...
book-memex archive <uri> [--hard] | restore <uri>
book-memex serve [LIBRARY]              # FastAPI UI + /read/{book_id} reader
book-memex mcp [LIBRARY]                # Stdio MCP server (alias: mcp-serve)
```

Config: `$XDG_CONFIG_HOME/book-memex/config.json` (fallback: pre-rename `ebk` config).

## Architecture

- **Entrypoints**: `cli.py` (Typer with `rich_markup_mode=None` and lazy `rich` proxies), `library_db.py` (`Library` + `QueryBuilder`), `server.py` (FastAPI + OPDS + `/read/{book_id}`). `book_memex/__init__.py` resolves `Library` and `__version__` lazily.
- **Core (`core/`)**: DB-free helpers — `uri.py` (`book-memex://{book,marginalia,reading}/<id>` + `#page`/`#epubcfi`/`#offset` fragments), `soft_delete.py`, `fts.py` (FTS5 literal sanitizer via `arkiv.kit.fts`).
- **Database (`db/`)**: `models.py` (ORM + `before_flush` change-cursor hook), `session.py` (per-library `Engine` + `scoped_session`, `foreign_keys=ON`, `busy_timeout=30000`, `cache_size=-64000`, `temp_store=MEMORY`, `mmap_size=268435456`, `synchronous=NORMAL` in WAL), `additive.py` (open-time columns/indexes), `migrations.py`, `heavy_migrations.py` (`lib migrate` only), `change_cursor.py`.
- **Services (`services/`)**: `book_search`, `content_extraction/{epub,pdf,txt}`, `content_indexer`, `content_search`, `content_repair`, `marginalia_service`, `reading_session_service`, `book_lifecycle`, `book_merge` (`book_aliases`), `changes`, `activity`, `fragment_resolver`, `tombstones`, `arkiv_import`, `tag_service`, `queue_service`, `import_service`, `export_service`.
- **MCP (`mcp/`)**: `server.py` (lazy imports; 21 canonical contract-v2 tools with per-call rollback and session release), `tools.py`, `schema.py` (C14 `get_schema`), `sql_executor.py` (`run_sql` via `arkiv.kit.sql.run_readonly`, blocking `PRAGMA database_list`).
- **Views, Exports, Web**: `views/dsl.py` (SQL-compiled views DSL), `exports/{arkiv,html_app,html_library,opds_export,echo_export,projection,html_safety,sqlite_snapshot}.py`, `web_security.py` (loopback Host + same-origin write guard + strict CSP), `request_session.py`, `_display.py`.

## Invariants

- **Open policy**: Only `lib init` and `import` pass `create=True`. `mcp` and `serve` open with `Library.open(path, create=False, migrate=False)`.
- **Soft delete & tombstones**: Default search, views, OPDS, and publication exports exclude archived books and their children. `get_record(uri)` resolves archived records and merged aliases (`book_aliases`). Hard deletes write `tombstones`; MCP `archive_record(hard=True)` requires `BOOK_MEMEX_MCP_HARD_DELETE=1` and refuses merged-away URIs.
- **Migrations**: Cheap additive steps run on open; heavy FTS rebuilds/backfills run only via `lib migrate` after a backup-API snapshot.
- **FTS5**: Route user text through `core/fts.py`; `raw_fts=True` is explicit opt-in.
- **Startup hygiene**: Keep `sqlalchemy`, `rich`, `fastapi`, `ebooklib`, `fitz`, `pypdf`, `bs4`, and `services` out of CLI startup (`test_lazy_imports.py`) and extraction libs out of MCP open (`test_lazy_imports_mcp.py`).
