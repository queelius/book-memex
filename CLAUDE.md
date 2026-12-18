# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project overview

**book-memex**. An eBook library manager evolving into the book-domain archive of the `*-memex` family. (The directory, package, and GitHub repo are all `book-memex`/`book_memex` as of 2026-04-22; a legacy `ebk` CLI shim is retained, and a pre-rename `~/.config/ebk/config.json` is still read when `$XDG_CONFIG_HOME/book-memex/config.json` does not exist.) See `~/github/memex/CLAUDE.md` for ecosystem conventions and `docs/superpowers/specs/2026-04-15-book-memex-v1-design.md` for the v1 design. Phases 1 (rename + URI-addressable marginalia + soft-delete + CRUD surfaces), 2 (content extraction + FTS5 per-segment search), and 3 (browser reader) are all complete. The README opens with why the archive exists; keep that section in step with what the code does.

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
pytest                                              # All tests (~1630)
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
- **Opening a library.** CLI commands open through `cli.open_library()` -> `open_guard.open_existing()`: a path without a real `library.db` is refused (`NotALibraryError`; only `lib init` and the imports pass `create=True`), and when a migration is pending a SQLite backup-API snapshot goes to `<library>/backups/library.pre-migrate-<UTC>.db` (after a free-space check) before `Library.open` migrates. `lib migrate` takes one such snapshot when registered or heavy steps are pending (`--no-backup` skips it). `serve`, `server.init_library` and `mcp` refuse a non-library too, and refuse a pending migration (`MigrationPendingError`, naming `lib migrate`) instead of snapshotting inside a client's startup. Snapshots are written to `<name>.partial` and renamed when complete (`exports/sqlite_snapshot.py`). The probes open `mode=rw` (never `mode=ro`), so a hot journal from a crash is rolled back instead of making the library look unreadable. The policy lives in `Library.open(path, echo=False, *, create=True, migrate=True)`: `create=False` refuses a non-library (`ensure_library`, nothing created, a missing parent included) and `migrate=False` refuses a pending registered migration (`refuse_if_pending`). `open_existing` passes both through, and `server.init_library` and `mcp/server.py` `run_server` open with `create=False, migrate=False`; the defaults (create, migrate) keep the Python API's behaviour for scripts and tests. `mcp` never creates its store: a missing library is one stderr line naming the path and `open_guard.CREATE_COMMAND` (`book-memex lib init <path>`), exit 1, before any JSON-RPC (closure decision D12). Messages name commands with literal `<path>`/`<id>`/`<uri>` placeholders and never paste a user's value into one; the `lib migrate` hint, which must name the path, shell-quotes it (`open_guard.migrate_command`; a path with a control character gets the `<library>` placeholder instead, since a quoted newline would still split the line), and `open_guard.show_path` shows a path with a control character as `repr` so a message stays on one line (D13). Opening never runs heavy steps (see "Migration pattern").
- **Single-purpose helpers.** `ident.py` (content hashing for durable IDs), `opds.py` (OPDS 1.2 catalog, ~750 LOC), `search_parser.py`, `extract_metadata.py`, `calibre_import.py`, `config.py` (`$XDG_CONFIG_HOME/book-memex/config.json`, falling back to an existing `ebk` config; warnings go to stderr), `remote_import.py` (URL/OPDS downloads and ISBN lookups shared by CLI and REST: streamed, size-capped, temp dirs always removed, ISBN dedupe on the identifier row; `parse_feed` refuses a remote OPDS feed that declares a DTD and `fetch_feed` caps it at 16 MiB), `web_security.py` (the `serve` request guard), `request_session.py` (`RequestSessionRoute`: every REST and OPDS handler releases the thread's scoped session when it returns, so the 15-connection pool is never held by idle worker threads; it releases the served library's own registry, recorded by `set_served_library` from `server.set_library` / `init_library` / `opds.set_library`, not the process's last-opened library), `eager.py` (`BOOK_LOAD_OPTIONS` / `preload_books`: batch-load a page of books with their authors, files, covers, subjects, tags and personal row; listings and exporters use it instead of per-book lazy loads), `open_guard.py` (see "Opening a library"), `_ebk_alias.py` (legacy `ebk` CLI shim; remove post-v1).
- **`core/`**: pure-Python building blocks with no DB dependency. `uri.py` (URI builder/parser on `arkiv.kit.uri`; the docstring lists the fragment grammar), `soft_delete.py` (`filter_active` / `archive` / `restore` / `hard_delete`), `fts.py` (FTS5 literals via `arkiv.kit.fts`: `fts_query`, and the older `safe_fts_query`).
- **`db/`**: `models.py` (all SQLAlchemy ORM; a `before_flush` hook stamps `changed_at` on every written book, note and session and bumps `books.updated_at` when personal metadata or an owned collection (authors, subjects, tags, files) changes; linking a note or session is not a book edit), `change_cursor.py` (which column `get_record_kinds` declares: `changed_at` once `lib migrate` has run step `backfill_changed_at`, `updated_at` before), `session.py` (`open_database` gives each `Library` its own engine and `scoped_session` registry, so closing one library never disposes another's; connections set `foreign_keys`, `busy_timeout=30000` and, in WAL mode, `synchronous=NORMAL`; a `savepoint` hook emits the BEGIN pysqlite leaves out, so a SAVEPOINT opened first nests instead of committing; `prepare_schema` runs on open; `sqlite_url()` builds engine URLs with `URL.create`, never an f-string, so `?`/`#`/`%` in a library path are safe), `additive.py` (cheap steps run on every open: nullable columns, indexes), `heavy_migrations.py` (steps only `lib migrate` runs, plus `set_journal_mode`, the body of `lib journal-mode`; its snapshot and `InsufficientSpaceError` are the open guard's), `migrations.py` (`CURRENT_SCHEMA_VERSION = 12`, the `MIGRATIONS` list, `run_all_migrations`).
- **`services/`**: one module per domain operation. `marginalia_service`, `reading_session_service`, `personal_metadata_service`, `tag_service`, `queue_service`, `view_service`, `import_service` (`ImportOutcome` / `last_outcome` say whether an import created a book, added a format, or hit a duplicate or a soft-deleted book's file), `export_service`, `text_extraction` (full-file), `content_extraction/{epub,pdf,txt}.py` (per-segment adapters), `content_indexer` (persists segments inside a SAVEPOINT, maintains `book_content_fts`), `content_search` (the one content-search SQL + hit shaper, soft-delete aware), `book_merge` (`merge_book_into`, the one merge used by `Library.merge_books` and MCP `merge_into`; records `book_aliases`; `resolve_alias`), `content_repair` (resumable `repair_content`, `finalize_content_repair`, the open-time warning, and `run_repair_command`, the body of both `book-memex lib repair-content <library> [--status|--finalize] [--limit N]` and `python -m book_memex.services.content_repair`; messages name the CLI command through `REPAIR_COMMAND`), `annotation_extraction` (imports EPUB/PDF annotations), `book_lifecycle` (archive, restore and hard delete of a book, shared by `Library` and MCP), `tombstones` (a `tombstones` row per hard-deleted record), `book_search` (MCP `search_books`), `changes` (MCP `list_changes`, contract C16: upserts on the declared change time plus tombstones, ordered by (time, uri), opaque cursor), `activity` (`recent_activity`, `library_stats`; by default a reading session of an archived book and a note whose linked books are all archived are hidden with the book and not counted live: `note_hidden_with_books_sql`, also used by `list_marginalia` and `list_reading_sessions` when no book is named), `fragment_resolver` (URI fragment to bounded segment text).
- **`mcp/`**: `server.py` registers the contract-v2 tools (21, plus 8 deprecated aliases kept for one release; every tool carries `readOnlyHint`/`destructiveHint`, and `serverInfo.version` is the package version), each wrapped so a failing call rolls back and every call releases the scoped session (one failed write used to poison the long-lived server); `tools.py` holds the `*_impl` functions; `schema.py` builds the C14 `get_schema` result; `sql_executor.py` runs read-only SQL through `arkiv.kit.sql.run_readonly` (`run_sql` returns the C12 envelope with `SqlBounds`, overridable by `BOOK_MEMEX_SQL_DEFAULT_LIMIT` / `_MAX_LIMIT` / `_MAX_BYTES` / `_DEADLINE_S`; `PRAGMA database_list` is refused; `ReadOnlySQLExecutor` / `execute_sql_impl` keep the older list-row shape, over the same runner, and no tool or command calls them; `readonly_uri()` builds the `mode=ro` URI). The CLI's `query sql` and the views DSL `{sql: ...}` selector call `arkiv.kit.sql.run_readonly` themselves. Hard delete over MCP needs `BOOK_MEMEX_MCP_HARD_DELETE=1` in the server environment; the refusal names the CLI's `book-memex archive --hard <uri>` (`tools.HARD_DELETE_COMMAND`). `update_books` refuses `archived_at` and `changed_at` (`tools._SYSTEM_FIELDS`): the lifecycle goes through `archive_record` / `restore_record`, which the CLI's top-level `archive <uri> [--hard]` and `restore <uri>` call too.
- **`server/static/` + `server/templates/`**: the web UI (`templates/index.html`, `static/app.{js,css}`; it was a 2,400-line string in `server.py` until December 2026) and the reader (`reader.{js,css,html}`, `reader_error.html`). Neither page has inline script, event handlers or style attributes (the UI uses event delegation through `data-action` / `data-submit` / `data-change`), so `SPA_CSP` is `script-src 'self'; style-src 'self'` and `READER_CSP` is `script-src 'self'` (the reader allows inline styles for EPUB chapters). Python modules cannot live under `server/` (it would shadow `server.py`), so server helpers sit at the top level (`request_session.py`: one DB session per request).
- **`exports/`**: one exporter per target. `arkiv.py` (JSONL + `schema.yaml`; identifiers as a sorted `{scheme, value}` list, so two ISBNs survive the round trip; reading sessions carry `updated_at` for `import arkiv --merge`), `html_library.py` (`export html`), `html_app.py` + `templates/html_app.html` + `vendored/` (`export html-app`; read-only, its only `localStorage` key is the theme, so the SPA half of workspace convention C7, an arkiv download of reader annotations, does not apply: there is nothing to round-trip, and `import arkiv --merge` is the merge path), `opds_export.py`, `echo_export.py`. The unused Hugo, Jinja, multi-facet, symlink-DAG and zip exporters were deleted in December 2026; `docs/about/changelog.md` ("Removed") has the `git show` pointers. Shared helpers: `html_safety.py` (`json_for_script` for every inline `<script>` JSON blob, `escape_html`), `projection.py` (which books and notes a publication may show), `sqlite_snapshot.py` (backup-API snapshot plus `integrity_ok`).
- **`views/`**: SICP-style composable DSL (`{select, transform, order}` over `selector` / `predicate` / `transform` / `ordering` primitives). `dsl.py` compiles a definition to one SQL query over `books` (selection, predicates, overrides, ordering and paging all in SQL; `evaluate_page` and `evaluate_ids` return a page or the ids without loading every book). The `{sql: ...}` selector runs through `arkiv.kit.sql.run_readonly` on a path-safe read-only URI; the REST API (`server._rest_view_service`) gives it `ViewEvaluator.SQL_SELECTOR_DEADLINE_S` (5 s), and the CLI runs it unbounded (`sql_deadline_s=None`, the default). A user view's cached count is committed before its page is loaded, so the page is not expired. Title and author ordering use `bm_casefold`, a deterministic SQL function registered on each connection, so the order matches the old Python sort (`str.casefold`). See the `views/dsl.py` docstring for the grammar; `view_service.py` persists saved views.
- **`similarity/`**: book-similarity utilities (unchanged pre-Phase 1).

### Key conventions

**URIs (Phase 1 addition).** Every memex-family record carries a `uri` property. Builders and parser live in `book_memex.core.uri`:
```python
from book_memex.core.uri import build_book_uri, parse_uri
parsed = parse_uri("book-memex://marginalia/abc123")  # → ParsedUri(kind="marginalia", id="abc123", ...)
```
MCP tools accept either a bare uuid or a full URI (see `_extract_uuid` in `mcp/tools.py`). REST endpoints currently take integer book ids (cross-archive URI addressing is MCP-only for now).

**Soft delete.** Add `archived_at TIMESTAMP NULL` to any new record table. Use `book_memex.core.soft_delete.filter_active(query, Model, include_archived=...)` in list queries. Service-layer `archive()` is idempotent (preserves original timestamp on re-archive). REST `DELETE ?hard=true` opts into cascade delete; MCP `archive_record(uri, hard=true)` (and the deprecated `delete_*` tools) does so only when the server runs with `BOOK_MEMEX_MCP_HARD_DELETE=1`; the CLI's `book-memex archive --hard <uri>` does it for any kind (with a confirmation unless `-y`; a merged-away book URI is refused for hard delete on both surfaces, `tools.merged_into`, since it resolves to the survivor), and `book-memex restore <uri>` undoes a soft delete. Every hard delete of a book, note or reading session writes a `tombstones` row (`uri`, `kind`, `deleted_at` in `YYYY-MM-DDTHH:MM:SS.ffffffZ`); the table is created on open. Archived books are restored with `book restore <id>` or `POST /api/books/{id}/restore` and listed with `query list --archived`. A soft-deleted book is hidden from `Library.search`, `get_all_books`, `stats`, the reading queue, virtual libraries, and the MCP content-search and segment tools (`include_archived=True` opts back in; `services.content_search.ACTIVE_CONTENT_SQL` is the segment/file/book predicate). Views (`views/dsl.py`), OPDS, REST content search and every exporter skip archived books too. It keeps its queue position, personal tags, reviews and marginalia, so a restore is lossless. `get_record` still resolves it. Publication exports (html-app, html, json) drop notes whose linked books are all archived and strip archived links from the rest; arkiv (interchange) keeps every live note and strips only the archived links. Collection notes (no linked book) are always kept. `export echo` is a publication by default (no `library.db`); `--db` opts in to a private recovery snapshot, and the bundle README names the profile. `export echo --view` never ships `library.db`.

**Marginalia scope.** `Marginalia.scope` is a Python property derived from book linkage + location (`services.activity.marginalia_scope_sql` is the SQL twin). Linked books that were hard-deleted still count: their URIs stay in `marginalia.orphan_book_uris`, `target_uris` lists them, and importing a book with that URI re-links the note (`book_lifecycle.relink_orphans`).
- 0 books → `collection_note`
- 1 book, no location → `book_note`
- 1 book + location (page_number or position) → `highlight`
- 2+ books → `cross_book_note`

To filter by scope in list queries, the service fetches the DB-filtered rows then applies the scope predicate in Python. When `scope` is combined with `limit`, limit is applied AFTER scope-filtering (otherwise limit cuts off rows before they're classified).

**Migration pattern.** Three kinds of schema step (migration rule R5, audit 2026-12-17):
- *Additive* (`db/additive.py`): nullable `ADD COLUMN` and `CREATE INDEX IF NOT EXISTS`, idempotent, run on every open. New tables come from `create_all` on open.
- *Registered* (`db/migrations.py`): each a `migrate_X(library_path, dry_run=False) -> bool` with two-layer idempotency (`is_migration_applied` plus per-column checks); `run_registered_migrations` records them in `schema_versions` and runs on open (CLI opens snapshot `library.db` first; see "Opening a library"). The open guard (`open_guard.py`) makes `mcp` and `serve` refuse to start while one is pending, so a new registered migration blocks the live MCP server until `lib migrate` runs: prefer an additive or heavy step.
- *Heavy* (`db/heavy_migrations.py`): FTS rebuilds, trigger installs, backfills. Never run on open. `run_all_migrations` (the body of `lib migrate`) runs registered then heavy steps and snapshots `library.db` into `<library>/backups/` (after a free-space check) before the heavy ones unless `snapshot=False`; `lib migrate` passes `snapshot=False` when it has just snapshotted before registered steps, so one run writes one snapshot; each step is its own transaction, recorded in `heavy_migrations`, so an interrupted run resumes. A new library gets them at creation. Code must keep working until they run (see FTS5 below).

**FTS5.** Two independent FTS5 indexes, both porter + unicode61, maintained differently:
- `books_fts` mirrors book metadata (columns: `book_id` UNINDEXED, `title`, `description`, `extracted_text` truncated to 50k chars; no authors column). Every code path that changes a title or description, imports, merges or deletes a book writes it explicitly (`text_extraction.reindex_book_metadata`, delete then insert); after `lib migrate` (heavy step `books_fts_triggers`) triggers on `books` also keep title/description in step and the step removes ghost and duplicate rows. `Library.search` groups hits by book, so duplicates in an unmigrated library do not repeat results. `Library.search` compiles its query language (`search_parser.compile_search_query`): every term an FTS5 string literal, phrases kept, explicit AND, negations as `NOT IN` exclusions. An unknown `field:` is searched as text by default (`/api/search` and `/opds/search` pass user text through, so a pasted URL or `re:frame` is a plain search); `strict=True` makes it a `SearchSyntaxError` instead. Drives `Library.search()` and `/api/books?q=`.
- `book_content_fts` is an external-content FTS5 virtual table (`content='book_content'`, `content_rowid='id'`). After `lib migrate` (heavy step `book_content_fts_columns`) its columns are `content` and `title`, matching `book_content`, so `snippet()` and `'rebuild'` work and content search uses `snippet()`. Before it (migration 12's shape) the columns are `text`, `title`, `book_id`, `content_id`, which `book_content` does not have: FTS5 cannot read them back and `services/content_search` builds snippets in Python (`fts_has_content_column` decides). Segment anchoring on `book_content` uses three source columns: `segment_type` (`chapter`, `page`, etc.), `segment_index` (ordinal within the book), and `anchor` (JSON: CFI for EPUB, page+bbox for PDF, byte offset for plain text). Drives `/api/books/{id}/search`, `/api/search/content`, and the `search_content` / `get_segments` MCP tools (and the deprecated `search_book_content` / `search_library_content` / `get_segment`). Populated on import via `services/content_indexer.py` for the file just added, whatever its format (every format of a book is indexed; `index_book` uses a stable order); each file records `content_index_version`/`content_index_status`. `repair_content` (run as `book-memex lib repair-content <library>`, or `python -m book_memex.services.content_repair <library>`) re-extracts files that are not current, resumably; a library whose segments are still in the legacy `text_chunks` table logs a warning on open. Join through `rowid` -> `book_content.id` -> `files.book_id`. The MCP tools and the REST routes (`server._run_content_search`) both use `services/content_search.py`.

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

Core tables: `books`, `authors`, `subjects`, `tags` (hierarchical), `files`, `covers`, `personal_metadata` (ratings, favorites, `reading_progress` percentage, `progress_anchor` JSON), `marginalia` (highlights + notes + cross-book observations, with `uuid`, `color`, `scope`-deriving columns), `reading_sessions` (with `uuid`, `start_anchor`, `end_anchor`), `book_content` (per-segment text with `segment_type` + `segment_index` + `anchor` (JSON) columns; Phase 2), `views` / `view_items` (migration 7 saved views). The `concepts` / `book_concepts` / `concept_relations` tables of an unused knowledge-graph prototype have no models since 2026-12-18; `lib migrate` drops them (heavy step `drop_concept_tables`) only when all three are empty, and otherwise stops with their row counts and drops nothing. Until then a merge still moves `book_concepts` rows by SQL.

All memex-family record tables have `archived_at` columns (migration 9). Marginalia and reading_sessions have UNIQUE `uuid` (migration 10). `books_fts` mirrors book metadata; `book_content_fts` mirrors per-segment content (migrations 11+12, rebuilt by `lib migrate`). Added on open in 2026-12: `changed_at` on books, marginalia and reading_sessions (when this archive last wrote the row, local UTC clock; the C16 change cursor and every kind's `updated_column` once `lib migrate` has stamped every row; until then `updated_at` is declared, as before), `reading_sessions.updated_at` (NULL on older rows until `lib migrate` backfills it), `marginalia.orphan_book_uris`, `files.content_index_version`/`content_index_status`, and the `book_aliases` table (`alias_unique_id` -> `book_id`, `merged_at`): a merged-away book URI resolves to the survivor and `get_record` adds `merged_into`. `heavy_migrations` records the `lib migrate` steps. New writes use UTC everywhere; older `files.created_date`/`modified_date` and CLI-written `personal_metadata.date_started`/`date_finished` rows are local time (get_schema marks them `local-naive`, with a note). `updated_at` on the three record tables is the edit time: `import arkiv` and `--merge` write the bundle's there (new books included) because the next merge's last-writer-wins comparison reads it, so it is not a change cursor (review F2).

Library directory: `library.db`, `files/` (hash-prefixed), `covers/thumbnails/`, `backups/` (pre-migration snapshots).

## Test organization

Fixtures in `tests/conftest.py` and per-file: `temp_library`, `populated_library`, `fresh_library`, `lib_and_book`, `client_and_book` (FastAPI `TestClient` + `set_library(lib)`). Phase 2 extractor tests lean on `sample_epub` (3-chapter in-memory EPUB built with `ebooklib`) and `sample_pdf` (3-page reportlab PDF), both defined in the root `conftest.py`.

Key test files:
- `tests/test_uri.py`, `tests/test_soft_delete.py` (core helpers)
- `tests/test_migration_9_archived_at.py`, `tests/test_migration_10_uri_columns.py`
- `tests/test_model_new_columns.py` (ORM visibility + URI properties)
- `tests/test_marginalia_service_extended.py`, `tests/test_reading_session_service.py`
- `tests/test_server_marginalia.py`, `tests/test_server_reading.py` (REST via TestClient)
- `tests/test_mcp_marginalia_tools.py`, `tests/test_mcp_reading_tools.py` (MCP via direct impl calls)
- `tests/test_mcp_contract_v2.py` (every contract-v2 tool and alias through a real MCP client session)
- `tests/test_phase1_e2e.py` (REST ↔ MCP round-trip)
- `tests/test_exports.py::TestArkivExport`

Total: 1705 tests (1700 pass, 5 skip on 2026-12-18 after the closure-review fixes; 1684 and 5 after the closure pass; 1632 and 5 after the final review; 1629 and 5 on 2026-12-17, after merging tracks A and B; in a dev venv with every extra and `node` on PATH; tests that need a missing tool skip). The suite copies a template `library.db` into each new library (`tests/conftest.py`) and runs SQLite with `synchronous=OFF`; a full run took 108 s on the merge (about 300 s with other work on the 3 cores). Legacy-library tests build old schemas by hand: `tests/test_additive_open.py`, `tests/test_content_repair.py`. Phase 1-3 modules sit at 89-100% coverage. Run a single file with `make test-file FILE=tests/test_marginalia_service_extended.py` or directly via `pytest tests/<file>.py -v`.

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

- Simplify `MarginaliaService` verb surface (legacy `delete` + new `archive`/`restore`/`hard_delete`).
- Converting stored times to the C17 `...Z` text form and the legacy local-time rows to UTC (needs an explicit `lib migrate` step; new writes are UTC already).
- One extraction pass per import (book-A-P3): PDFs are still parsed twice (PyMuPDF for `extracted_texts`, pypdf for segments). Deriving full text from segments and dropping `extracted_texts` (book-A-P1) changes what similarity reads.
- Extract before opening the import's write transaction (book-A-B14); WAL is opt-in (`book-memex lib journal-mode wal`, `heavy_migrations.set_journal_mode`).
- PDF highlight overlay rendering (see limitations above).
- Mobile touch polish.
- Offline reader (service worker / PWA).
