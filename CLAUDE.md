# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project overview

**book-memex**. An eBook library manager evolving into the book-domain archive of the `*-memex` family. (The directory, package, and GitHub repo are all `book-memex`/`book_memex` as of 2026-04-22; a legacy `ebk` CLI shim is retained, and a pre-rename `~/.config/ebk/config.json` is still read when `$XDG_CONFIG_HOME/book-memex/config.json` does not exist.) See `~/github/memex/CLAUDE.md` for ecosystem conventions and `docs/superpowers/specs/2026-04-15-book-memex-v1-design.md` for the v1 design. Phases 1 (rename + URI-addressable marginalia + soft-delete + CRUD surfaces), 2 (content extraction + FTS5 per-segment search), and 3 (browser reader) are all complete.

Key capabilities as of Phase 3:
- SQLAlchemy + SQLite backend with FTS5 over metadata and per-segment `book_content`.
- URI-addressable records: `book-memex://book/<unique_id>`, `book-memex://marginalia/<uuid>`, `book-memex://reading/<uuid>`.
- Soft delete across marginalia, reading sessions, and (schema-ready) all other memex-family records.
- REST (`/api/marginalia`, `/api/reading/sessions`, `/api/reading/progress`, `/api/books/{id}/search`, `/api/search/content`) and MCP tool surfaces over the same operations.
- Browser reader at `/read/{book_id}` for EPUB and PDF with highlight capture, progress sync, three themes.
- arkiv export (`records.jsonl` + `schema.yaml`) including book, marginalia, reading kinds.
- Legacy `ebk` CLI alias with deprecation shim (to be removed post-v1).

## Development commands

```bash
make setup              # Create venv and install all deps
make install-dev        # Dev deps only

# Testing
pytest                                              # All tests (~1440)
pytest tests/test_server_marginalia.py -v           # Single file
make test-file FILE=tests/test_server_marginalia.py # Same, via Makefile
pytest -k "marginalia or reading" -v                # Keyword filter
pytest --cov=book_memex --cov-report=term-missing   # Coverage

# Code quality
make lint               # ruff, mypy
make format             # black, ruff (import order)

# Release
python -m build
twine upload dist/*
```

## Architecture

### Package layout

Top-level `book_memex/` mixes a few single-file modules with a handful of packages. `cli.py` (~6.5k LOC) and `server.py` (~1.8k LOC) still hold a lot of inline logic. Do not add more: put logic shared by the CLI and REST into a module (`remote_import.py`, `web_security.py`, `exports/projection.py`) or a service.

- **Entrypoints.** `cli.py` (Typer, `book-memex <group> <cmd>`), `library_db.py` (the `Library` class + fluent query API), `server.py` (FastAPI app: all REST endpoints, the `/read/{book_id}` reader shell, OPDS routes). `book_memex/__init__.py` resolves `Library` and `__version__` lazily (module `__getattr__`), so `import book_memex.cli` and `book-memex --help` do not load SQLAlchemy; keep heavy imports inside the commands that need them.
- **Opening a library.** CLI commands open through `cli.open_library()` -> `open_guard.open_existing()`: a path without a real `library.db` is refused (`NotALibraryError`; only `lib init` and the imports pass `create=True`), and when a migration is pending a SQLite backup-API snapshot goes to `<library>/backups/library.pre-migrate-<UTC>.db` (after a free-space check) before `Library.open` migrates. `lib migrate` takes the same snapshot (`--no-backup` skips it). `serve`, `server.init_library` and `mcp` refuse a non-library too, and refuse a pending migration (`MigrationPendingError`, naming `lib migrate`) instead of snapshotting inside a client's startup. Snapshots are written to `<name>.partial` and renamed when complete (`exports/sqlite_snapshot.py`). The probes open `mode=rw` (never `mode=ro`), so a hot journal from a crash is rolled back instead of making the library look unreadable. `Library.open` itself (track A) still creates and migrates; the MCP server's own entry still calls it directly.
- **Single-purpose helpers.** `ident.py` (content hashing for durable IDs), `opds.py` (OPDS 1.2 catalog, ~750 LOC), `search_parser.py`, `extract_metadata.py`, `calibre_import.py`, `config.py` (`$XDG_CONFIG_HOME/book-memex/config.json`, falling back to an existing `ebk` config; warnings go to stderr), `remote_import.py` (URL/OPDS downloads and ISBN lookups shared by CLI and REST: streamed, size-capped, temp dirs always removed, ISBN dedupe on the identifier row; `parse_feed` refuses a remote OPDS feed that declares a DTD and `fetch_feed` caps it at 16 MiB), `web_security.py` (the `serve` request guard), `request_session.py` (`RequestSessionRoute`: every REST and OPDS handler releases the thread's scoped session when it returns, so the 15-connection pool is never held by idle worker threads), `eager.py` (`BOOK_LOAD_OPTIONS` / `preload_books`: batch-load a page of books with their authors, files, covers, subjects, tags and personal row; listings and exporters use it instead of per-book lazy loads), `open_guard.py` (see "Opening a library"), `_ebk_alias.py` (legacy `ebk` CLI shim; remove post-v1).
- **`core/`**: pure-Python building blocks with no DB dependency. `uri.py` (URI builder/parser), `soft_delete.py` (`filter_active` / `archive` / `restore` / `hard_delete`), `fts.py` (FTS5 query sanitizer: `safe_fts_query`).
- **`db/`**: `models.py` (all SQLAlchemy ORM), `session.py` (init, FTS5 trigger setup, `run_all_migrations` hook; `sqlite_url()` builds engine URLs with `URL.create`, never an f-string, so `?`/`#`/`%` in a library path are safe), `migrations.py` (`CURRENT_SCHEMA_VERSION = 12` plus the `MIGRATIONS` list).
- **`services/`**: one module per domain operation. `marginalia_service`, `reading_session_service`, `personal_metadata_service`, `tag_service`, `queue_service`, `view_service`, `import_service` (`ImportOutcome` / `last_outcome` say whether an import created a book, added a format, or hit a duplicate or a soft-deleted book's file), `export_service`, `text_extraction` (full-file), `content_extraction/{epub,pdf,txt}.py` (per-segment adapters), `content_indexer` (persists segments inside a SAVEPOINT, maintains `book_content_fts`), `content_search` (the one content-search SQL + hit shaper, soft-delete aware), `book_merge` (reviews and view overrides a merge must move), `annotation_extraction` (imports EPUB/PDF annotations).
- **`mcp/`**: `server.py` registers FastMCP tools (`execute_sql`, `get_schema`, `update_books`, plus ~20 domain tools), each wrapped so a failing call rolls back and every call releases the scoped session (one failed write used to poison the long-lived server); `tools.py` holds the `*_impl` functions that REST and MCP both call; `sql_executor.py` is the read-only SQL runner (`readonly_uri()` builds the `mode=ro` URI from a path; the authorizer admits `PRAGMA data_version` as a read so FTS5 tables open).
- **`server/static/` + `server/templates/`**: the web UI (`templates/index.html`, `static/app.{js,css}`; it was a 2,400-line string in `server.py` until December 2026) and the reader (`reader.{js,css,html}`, `reader_error.html`). Neither page has inline script, event handlers or style attributes (the UI uses event delegation through `data-action` / `data-submit` / `data-change`), so `SPA_CSP` is `script-src 'self'; style-src 'self'` and `READER_CSP` is `script-src 'self'` (the reader allows inline styles for EPUB chapters). Python modules cannot live under `server/` (it would shadow `server.py`), so server helpers sit at the top level (`request_session.py`: one DB session per request).
- **`exports/`**: one exporter per target. `arkiv.py` (JSONL + `schema.yaml`), `html_library.py` (`export html`), `html_app.py` + `templates/html_app.html` + `vendored/` (`export html-app`), `opds_export.py`, `echo_export.py`. The unused Hugo, Jinja, multi-facet, symlink-DAG and zip exporters were deleted in December 2026; `docs/about/changelog.md` ("Removed") has the `git show` pointers. Shared helpers: `html_safety.py` (`json_for_script` for every inline `<script>` JSON blob, `escape_html`), `projection.py` (which books and notes a publication may show), `sqlite_snapshot.py` (backup-API snapshot plus `integrity_ok`).
- **`views/`**: SICP-style composable DSL (`{select, transform, order}` over `selector` / `predicate` / `transform` / `ordering` primitives). `dsl.py` compiles a definition to one SQL query over `books` (selection, predicates, overrides, ordering and paging all in SQL; `evaluate_page` and `evaluate_ids` return a page or the ids without loading every book). The `{sql: ...}` selector runs through `arkiv.kit.sql.run_readonly` on a path-safe read-only URI; the REST API (`server._rest_view_service`) gives it `ViewEvaluator.SQL_SELECTOR_DEADLINE_S` (5 s), and the CLI runs it unbounded (`sql_deadline_s=None`, the default). A user view's cached count is committed before its page is loaded, so the page is not expired. Title and author ordering use `bm_casefold`, a deterministic SQL function registered on each connection, so the order matches the old Python sort (`str.casefold`). See the `views/dsl.py` docstring for the grammar; `view_service.py` persists saved views.
- **`similarity/`**: book-similarity utilities (unchanged pre-Phase 1).

### Key conventions

**URIs (Phase 1 addition).** Every memex-family record carries a `uri` property. Builders and parser live in `book_memex.core.uri`:
```python
from book_memex.core.uri import build_book_uri, parse_uri
parsed = parse_uri("book-memex://marginalia/abc123")  # → ParsedUri(kind="marginalia", id="abc123", ...)
```
MCP tools accept either a bare uuid or a full URI (see `_extract_uuid` in `mcp/tools.py`). REST endpoints currently take integer book ids (cross-archive URI addressing is MCP-only for now).

**Soft delete.** Add `archived_at TIMESTAMP NULL` to any new record table. Use `book_memex.core.soft_delete.filter_active(query, Model, include_archived=...)` in list queries. Service-layer `archive()` is idempotent (preserves original timestamp on re-archive). REST `DELETE ?hard=true` and MCP tools with `hard=True` opt into cascade delete. Archived books are restored with `book restore <id>` or `POST /api/books/{id}/restore` and listed with `query list --archived`. A soft-deleted book is hidden from `Library.search`, `get_all_books`, `stats`, the reading queue, virtual libraries, and the MCP content-search and segment tools (`include_archived=True` opts back in; `services.content_search.ACTIVE_CONTENT_SQL` is the segment/file/book predicate). Views (`views/dsl.py`), OPDS, REST content search and every exporter skip archived books too. It keeps its queue position, personal tags, reviews and marginalia, so a restore is lossless. `get_record` still resolves it. Publication exports (html-app, html, json) drop notes whose linked books are all archived and strip archived links from the rest; arkiv (interchange) keeps every live note and strips only the archived links. Collection notes (no linked book) are always kept. `export echo` is a publication by default (no `library.db`); `--db` opts in to a private recovery snapshot, and the bundle README names the profile. `export echo --view` never ships `library.db`.

**Marginalia scope.** `Marginalia.scope` is a Python property (not SQL-queryable) derived from book linkage + location:
- 0 books → `collection_note`
- 1 book, no location → `book_note`
- 1 book + location (page_number or position) → `highlight`
- 2+ books → `cross_book_note`

To filter by scope in list queries, the service fetches the DB-filtered rows then applies the scope predicate in Python. When `scope` is combined with `limit`, limit is applied AFTER scope-filtering (otherwise limit cuts off rows before they're classified).

**Migration pattern.** Each migration is a `migrate_X(library_path, dry_run=False) -> bool` function in `db/migrations.py`. Two-layer idempotency: `is_migration_applied(engine, name)` short-circuit plus per-column defensive checks before each `ALTER TABLE`. Migrations do NOT call `record_migration` themselves; `run_all_migrations` records them. `CURRENT_SCHEMA_VERSION` is bumped per migration. `init_db` runs `run_all_migrations` on every `Library.open()`; CLI opens snapshot the database first (see "Opening a library").

**FTS5.** Two independent FTS5 indexes, both porter + unicode61, maintained differently:
- `books_fts` mirrors book metadata (columns: `book_id`, `title`, `description`, `extracted_text` truncated to 50k chars; no authors column). It is **not** trigger-maintained: it is populated only at text-extraction time (`text_extraction.py`), so metadata edits and deletes do not update it and ghost rows can linger after a delete (see "Deferred post-v1": books_fts reindex). Drives `Library.search()` and `/api/books?q=`.
- `book_content_fts` is an external-content FTS5 virtual table (`content='book_content'`, `content_rowid='id'`). Indexed columns: `text` (mirrors `book_content.content`) and `title`; `book_id` and `content_id` are UNINDEXED join-back columns. Segment anchoring on `book_content` uses three source columns: `segment_type` (`chapter`, `page`, etc.), `segment_index` (ordinal within the book), and `anchor` (JSON: CFI for EPUB, page+bbox for PDF, byte offset for plain text). Drives `/api/books/{id}/search`, `/api/search/content`, and the `search_book_content` / `search_library_content` / `get_segments` MCP tools. Populated on import via `services/content_indexer.py`; re-indexable via `book-memex reindex-content`. Caveat (audit 2026-12-17, book-A-B5): `book_content` has no `text`, `book_id` or `content_id` columns, so FTS5 cannot read those declared columns back: `snippet()` and the `'rebuild'` command fail, and snippets are built in Python (`services/content_search.make_snippet`). Join through `rowid` -> `book_content.id` -> `files.book_id` instead. The MCP tools use `services/content_search.py`; the REST routes in `server.py` still carry their own copy of that SQL.

Always route user-supplied FTS5 queries through `book_memex.core.fts.safe_fts_query` before passing to SQLite; it escapes quotes and neutralizes special syntax.

### Key patterns

**Fluent Query API** (unchanged from pre-Phase 1):
```python
results = (lib.query()
    .filter_by_author("Knuth")
    .filter_by_language("en")
    .order_by("title")
    .limit(20).all())
```

**REST and MCP.** The two surfaces overlap but are not at parity: check both before assuming a twin exists. REST uses integer book IDs and returns Pydantic response models. MCP uses URIs where applicable and returns plain dicts. Where both exist the serialization shape matches: `uuid`, `uri`, ISO timestamps, nullable `archived_at`, `scope`/`book_ids`/`book_uris` where relevant.

**Web server security.** `book-memex serve` binds loopback unless `--allow-remote` (an empty host means `127.0.0.1`). `web_security.LocalRequestGuard` rejects non-loopback `Host` headers unless `--allow-remote`, and rejects POST/PUT/PATCH/DELETE carrying a foreign `Origin` (or `Sec-Fetch-Site: cross-site`); requests without `Origin` and all GETs (OPDS) pass. Writes are same-origin only (no trusted foreign origins, no CORS middleware), so another local port such as a dev server on `:3000` is foreign. `/` and `/read/...` send a CSP (`SPA_CSP`, `READER_CSP`) with `script-src 'self'` and no inline script; keep it that way: new UI code goes in `server/static/app.js` with a `data-action` entry in `CLICK_ACTIONS`, never an `on*=` attribute. Tests admit TestClient's `Host: testserver` through an autouse fixture in `tests/conftest.py`. Any metadata the SPA writes into markup goes through its `escapeHtml`; descriptions go through `sanitizeDescription`.

**Progress semantics.** `POST /api/reading/progress` rejects backward percentage with 409 Conflict. `PATCH /api/reading/progress` always wins. MCP `set_reading_progress_impl(force=True)` is the `PATCH` equivalent.

## Database schema

Core tables: `books`, `authors`, `subjects`, `tags` (hierarchical), `files`, `covers`, `personal_metadata` (ratings, favorites, `reading_progress` percentage, `progress_anchor` JSON), `marginalia` (highlights + notes + cross-book observations, with `uuid`, `color`, `scope`-deriving columns), `reading_sessions` (with `uuid`, `start_anchor`, `end_anchor`), `book_content` (per-segment text with `segment_type` + `segment_index` + `anchor` (JSON) columns; Phase 2), `views` / `view_items` (migration 7 saved views), `concepts` / `book_concepts` / `concept_relations` (knowledge graph; flagged as federation-candidate).

All memex-family record tables have `archived_at` columns (migration 9). Marginalia and reading_sessions have UNIQUE `uuid` (migration 10). `books_fts` mirrors book metadata; `book_content_fts` mirrors per-segment content (migrations 11+12).

Library directory: `library.db`, `files/` (hash-prefixed), `covers/thumbnails/`.

## Test organization

Fixtures in `tests/conftest.py` and per-file: `temp_library`, `populated_library`, `fresh_library`, `lib_and_book`, `client_and_book` (FastAPI `TestClient` + `set_library(lib)`). Phase 2 extractor tests lean on `sample_epub` (3-chapter in-memory EPUB built with `ebooklib`) and `sample_pdf` (3-page reportlab PDF), both defined in the root `conftest.py`.

Key test files:
- `tests/test_uri.py`, `tests/test_soft_delete.py` (core helpers)
- `tests/test_migration_9_archived_at.py`, `tests/test_migration_10_uri_columns.py`
- `tests/test_model_new_columns.py` (ORM visibility + URI properties)
- `tests/test_marginalia_service_extended.py`, `tests/test_reading_session_service.py`
- `tests/test_server_marginalia.py`, `tests/test_server_reading.py` (REST via TestClient)
- `tests/test_mcp_marginalia_tools.py`, `tests/test_mcp_reading_tools.py` (MCP via direct impl calls)
- `tests/test_phase1_e2e.py` (REST ↔ MCP round-trip)
- `tests/test_exports.py::TestArkivExport`

Total: 1440 tests (all pass in a dev venv with every extra and `node` on PATH, as of 2026-12-17; tests that need a missing tool skip). Phase 1-3 modules sit at 89-100% coverage. Run a single file with `make test-file FILE=tests/test_marginalia_service_extended.py` or directly via `pytest tests/<file>.py -v`.

## Entry points

- **CLI**: `book-memex` → `book_memex.cli:app`. Legacy `ebk` → `book_memex._ebk_alias:main` (deprecation shim).
- **Python API**: `from book_memex.library_db import Library; lib = Library.open(path)`.
- **Web server**: `book-memex serve` → FastAPI on port 8000 (needs the `server` extra, which includes uvicorn). `--reload` runs the `book_memex.server:create_app_from_env` factory.
- **MCP server**: `book-memex mcp [LIBRARY_PATH]` → stdio MCP (`mcp-serve` is kept as an alias; both refuse a non-library and a pending migration, and print only to stderr). Path falls back to the config file's `library.default_path` when omitted. Nothing but JSON-RPC goes to stdout.

## Reader (Phase 3)

Browser-based EPUB/PDF reader at `/read/{book_id}` served by `book_memex.server`:

- **Endpoints.** `GET /read/{book_id}` renders the reader shell and embeds book metadata as a non-executed JSON block (`<script type="application/json" id="book-data">`) that `reader.js` parses; `GET /read/{book_id}/file` streams the raw EPUB/PDF. The client pulls existing highlights and last-known progress via the Phase 1 REST surface (`/api/marginalia?book_id=...`, `/api/reading/progress?book_id=...`).
- **Static assets** at `book_memex/server/static/` (`reader.js` ~850 LOC, `reader.css`).
- **Templates** at `book_memex/server/templates/` (`reader.html`, `reader_error.html`).
- **Adapter pattern.** `reader.js` defines a `ReaderAdapter` interface with two implementations: `EpubAdapter` wraps EPUB.js 0.3.93 + JSZip 3.10.1, `PdfAdapter` wraps PDF.js 4.0.379 (worker `pdf.worker.min.mjs`). All four libraries are **vendored** under `book_memex/server/static/vendor/` and served from `/static/vendor/` (no CDN), so the reader carries no third-party supply-chain or availability dependency. The shell chooses per-book based on MIME type.
- **Server-side state.** All reader state is persisted via the existing Phase 1/2 REST endpoints. Highlights go to `Marginalia` (`POST /api/marginalia`), progress to `PersonalMetadata.progress_anchor` + `reading_progress` (`PATCH /api/reading/progress`), sessions to `ReadingSession` (`POST /api/reading/sessions`). A pending (debounced) progress save is flushed on `pagehide` and when the tab is hidden, with a keepalive `fetch`. The reader does not introduce new state tables or endpoints.
- **Themes.** Three themes (light, dark, sepia). Selection is stored client-side in `localStorage.bookMemexReaderTheme`. CSS custom properties drive the shell; EPUB.js `themes.register()` + `themes.select()` propagates into the rendered EPUB iframe.
- **Limitations** (see "Known limitations" below).

## Known limitations

- **DRM-protected ebooks cannot be rendered.** EPUB.js and PDF.js do not decrypt Adobe DRM, Amazon KFX, or similar. Out of scope forever; use original vendor readers.
- **Mobile touch UX is functional but not polished.** Selection and toolbar work on touch, but highlight handles and long-press behavior are not tuned for small screens.
- **PDF highlights are not visually re-painted in v1.** PDF highlight captures are stored server-side (with CFI-like anchors) but PdfAdapter does not re-render them as overlays on PDF pages. EPUB highlights paint correctly on reload via EPUB.js annotations.
- **No offline/PWA support.** No service worker; reading requires a live connection to the `book-memex serve` instance. (The reader libraries are vendored locally rather than CDN-loaded, so the instance itself needs no internet access, but the browser still talks to the running server for metadata, highlights, progress, and file streaming.)

## Deferred post-v1

- REST content search (`_run_content_search` in `server.py`) still carries its own copy of the content-search SQL. Both copies filter archived books, files and segments; switch the REST routes to `services.content_search` so there is one query.
- Simplify `MarginaliaService` verb surface (legacy `delete` + new `archive`/`restore`/`hard_delete`).
- Migrate Concept graph to the federation layer (`memex`) once it exists.
- PDF highlight overlay rendering (see limitations above).
- Mobile touch polish.
- Offline reader (service worker / PWA).
