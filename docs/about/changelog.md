# Changelog

Project changelog and release notes. Entries before the April 2026 rename refer
to the project by its old name, `ebk`, and use the command names of that time;
many of those commands have since been renamed or removed (see the
[CLI Reference](../user-guide/cli.md) for the current surface).

## Unreleased: book-memex (2026-04 onward)

### Rename

- `ebk` was renamed to **book-memex**: package `book_memex`, console script
  `book-memex`, GitHub repository `queelius/book-memex`. The `ebk` command remains
  as a deprecation shim until after v1. The config file stays at
  `~/.config/ebk/config.json`.

### memex ecosystem integration

- URI-addressable records (`book-memex://book/...`, `.../marginalia/...`,
  `.../reading/...`) with position fragments.
- Soft delete (`archived_at`) across record tables; `book delete` archives by
  default, `--hard` opts into physical deletion.
- Marginalia (highlights, book notes, cross-book notes, collection notes) and
  reading sessions over REST and MCP.
- Per-segment content extraction (`book_content`, `book_content_fts`), content
  search endpoints and MCP tools, `extract`, `reindex-content`, and
  `reindex-metadata` commands.
- Browser EPUB/PDF reader at `/read/{book_id}` with vendored reader libraries.
- arkiv export/import (`export arkiv`, `import arkiv`) using the `arkiv` package's
  bundle I/O, and the single-file `export html-app`.
- MCP `get_record` and `get_record_kinds` (record-resolution contract), plus
  marginalia, reading, and content-search tools.
- `serve` binds loopback by default and requires `--allow-remote` otherwise.

### December 2026 audit (structure and performance)

- `book-memex mcp` starts the MCP server; `mcp-serve` stays as an alias.
- Commands other than `lib init` and the imports refuse a path that is not a
  library instead of creating one. Before any migration, `library.db` is
  copied to `<library>/backups/` (`lib migrate --no-backup` skips it); the
  copy is atomic. `serve` and `mcp` refuse a library with a pending migration
  and name `lib migrate`, instead of copying and migrating inside a client's
  startup. A library left with a hot journal by a crash opens normally.
  These errors print on unwrapped lines, with the library path shell-quoted
  in the suggested `book-memex lib migrate <path>`, so the command can be
  copied in one piece.
- A `--sql` view gets 5 seconds through the web API; the CLI runs it to
  completion. `export html` reports a view it leaves out on stderr.
- `export echo` no longer includes `library.db` by default; `--db` adds it
  as a private recovery snapshot, and the bundle README names its profile.
- Views compile to one SQL query, and listings and exports load books in
  batches. On 5,000 synthetic books: `/api/books` 55 to 30 ms warm (156 to
  16 statements), the top-rated view 634 to 40 ms (1,783 to 11 statements),
  `export html` 8.9 to 2.6 s (25,727 to 675).
- `book-memex --help` starts in about a quarter of a second (was about one
  second), because the package no longer imports SQLAlchemy at import time.
- `query sql` accepts `WITH` (including `RECURSIVE`), `VALUES` and read
  `PRAGMA`s, and has `--timeout`.
- The web UI moved out of `server.py` into `server/templates` and
  `server/static`. The web UI and the reader send a Content-Security-Policy
  with no inline script.
- Blocking REST and OPDS handlers run in worker threads with one database
  session per request (30 concurrent requests used to exhaust the connection
  pool for 30 seconds).
- REST imports report whether each file was imported, added a format, or was
  a duplicate. `import add` keeps the language read from the file unless
  `--language` is given.
- Remote OPDS feeds that declare a DTD, or exceed 16 MiB, are refused.
- Exported times are UTC in one form, `YYYY-MM-DDTHH:MM:SS.ffffffZ`.
- `pyproject.toml` is the only packaging file (`setup.py`,
  `requirements-core.txt` and `environment.yml` were removed). Core
  dependencies gain `arkiv>=0.4.2` and `httpx`; `jinja2` moved to the
  `server` extra.

### December 2026 audit (database, MCP and search)

- The MCP server follows the memex archive contract v2: bounded read-only
  `execute_sql`, `get_schema` with time zones and enums, `get_record` with
  text at a page, EPUB CFI or byte offset, `search_books`, `search_content`,
  `get_segments`, `list_changes`, `recent_activity`, `library_stats`, and
  `archive_record` / `restore_record` for every record kind. The older tool
  names stay for one release. Hard delete over MCP needs
  `BOOK_MEMEX_MCP_HARD_DELETE=1`, and every hard delete leaves a tombstone.
- `list_marginalia` without a target lists every note, most recently changed
  first. It used to list collection notes only; that is now
  `scope=collection_note`.
- The heavy schema steps (FTS rebuilds, trigger installs, backfills) no
  longer run when a library is opened; `lib migrate` runs them after one
  snapshot to `<library>/backups/`, and everything works before that.
- `lib repair-content` rebuilds the passage index of a library whose
  segments are still in the legacy `text_chunks` table, resumably, and
  `--finalize` drops that table. Every format of a book is indexed.
- `lib journal-mode wal|delete` switches the journal mode (opt-in).
- `import arkiv --merge` applies newer records (last writer wins, never
  erasing local values), and the import is one transaction. `export arkiv`
  writes identifiers as a list, so a book with two ISBNs keeps both.
- Search words are matched literally (`C++`, `self-help`); an unknown
  `field:` is searched as text; negations exclude books.
- A book merged into another keeps resolving by its old URI, and a note
  about a hard-deleted book keeps that book's URI.

### December 2026 audit (closure pass, 2026-12-18)

- `book-memex archive <uri> [--hard]` and `book-memex restore <uri>` archive,
  hard-delete and restore any record by URI: a book, a note or a reading
  session. The CLI had no hard delete for notes or reading sessions; the MCP
  hard-delete refusal now names `book-memex archive --hard <uri>`.
- `Library.open(path, create=False, migrate=False)` is the one open policy
  for the CLI, the REST server and the MCP server. `mcp` never creates or
  migrates a library: a missing one (a missing parent directory included) is
  one stderr line naming the path and `book-memex lib init <path>`, exit 1,
  before any JSON-RPC.
- Messages never paste a path, id or URI into a suggested command: they use
  `<path>`, `<id>` and `<uri>` placeholders, and the one hint that must name a
  path (`lib migrate`) shell-quotes it, or uses `<library>` when the path
  holds a control character, so the message stays on one line. `import calibre` and `import folder`
  named a command that does not exist (`book-memex init`).
- `lib migrate` drops the unused `concepts`, `book_concepts` and
  `concept_relations` tables, only when all three are empty and after its
  snapshot; otherwise it stops with their row counts and drops nothing (one
  message, no traceback). The `Concept` models are gone
  (`git show 1e938cd:book_memex/db/models.py`).
- `lib migrate` refuses a `library.db` that is not a book-memex library. It
  used to add `schema_versions`, `tags` and `book_tags` to any SQLite file
  there before failing.
- `update_books` refuses `archived_at` and `changed_at`: archiving goes through
  `archive_record`, which keeps the first archive time.
- A hard delete through the URI of a book merged into another is refused on
  the CLI and over MCP, and names the surviving book: the alias resolved to
  the survivor, so `archive --hard -y` deleted it and everything merged into
  it. Archiving and restoring through the alias still work and name the
  survivor.
- `query search --strict` reports an unknown `field:` on stderr and exits 2.
  A query or title containing rich markup such as `[/]` no longer fails the
  search.
- Calibre imports count new books, duplicates and files of archived books,
  like folder imports, in the CLI and over REST; an entry is counted by its
  most significant format, not its last. An OPF with no identifier, or with a
  single one, no longer fails the import.
- `export arkiv` loads identifiers and reading sessions' books in batches
  (it ran one query per book and per session).
- `docs/integrations/mcp.md` describes the contract-v2 tools.

### Removed

Seven exporter modules and their templates had no caller (no CLI command,
REST route, service or test reached them). They were deleted in December 2026.
To recover one, read it from the last commit that had it:

```bash
git show 87221429fd8b22119bbd99c2b190c099eff265c0:book_memex/exports/<file>
```

| File | What it was |
|------|-------------|
| `exports/hugo.py` | Hugo content export (wrapper over `jinja_export`) |
| `exports/jinja_export.py` | Jinja2 Hugo exporter |
| `exports/templates/hugo/{book,index,library}.md` | its templates |
| `exports/multi_facet_export.py` | multi-facet HTML browser |
| `exports/templates/multi_facet_index.html` | its template |
| `exports/symlink_dag.py` | tag-hierarchy symlink tree with an HTML index |
| `exports/templates/advanced_index.html` | its template |
| `exports/base_exporter.py` | shared ABC for the multi-facet exporter |
| `exports/html_utils.py` | sanitizers used only by the two above |
| `exports/zip.py` | zip of a legacy JSON library directory |

`lib backup` (`.tar.gz` / `.zip`) and `export arkiv` (directory, `.zip`,
`.tar.gz`) cover the archive use; `export html` and `export html-app` cover the
browsable one.

## v0.5.1 (2026-03-13)

- Code quality fixes for the MCP module.

## v0.5.0 (2026-03-13)

- Added the MCP server (`ebk mcp-serve`) with `get_schema`, `execute_sql`, and
  `update_books`.
- Removed the AI/LLM layer (including `ebk enrich`), the interactive REPL shell,
  the VFS module, and the skills system, all superseded by MCP and the REST API.

## v0.4.5 (2026-03-10)

### Security Fixes

- **SQL injection fix in Views DSL**: Replaced bypassable keyword blocklist with defense-in-depth: read-only SQLite connections, authorizer callback whitelist (SELECT/READ/FUNCTION only), and multi-statement rejection
- **CORS restriction**: Server CORS policy restricted from wildcard (`*`) to localhost origins only, preventing cross-origin attacks on the local library API
- **Gemini API key protection**: Moved API key from URL query parameter (visible in logs/proxies) to `x-goog-api-key` header; added `LLMConfig.__repr__` with key redaction

### Bug Fixes

- **`Tag.full_path` AttributeError**: Added missing `full_path` property to Tag model, fixing export failures for tagged books
- **Circular view references**: Added cycle detection to Views DSL evaluator, preventing infinite recursion when views reference each other
- **Missing migration**: Added migration v7 for `views` and `view_overrides` tables, fixing upgrade path for existing databases

### Improvements

- Gemini provider now uses native `system_instruction` API field instead of fake user/model exchange
- Extracted `_build_payload()` in Gemini provider, eliminating duplicated payload construction
- Hoisted SQLite authorizer constants to class level for better performance
- Removed tracked backup files (`cli.py.backup`, `cli.py.grouped-backup`)

## v0.4.4 (2025-10-13)

### New Features

- **Anthropic provider**: Claude model support via `ebk/ai/llm_providers/anthropic.py`
- **Gemini provider**: Google Gemini model support via `ebk/ai/llm_providers/gemini.py`
- **Open Library integration**: Metadata lookup via Open Library API
- **Echo export**: New export format in `ebk/exports/echo_export.py`
- **CITATION.cff**: Added citation metadata file

### Improvements

- Code simplification and cleanup across CLI, decorators, and config modules
- LLM provider deduplication and shared base class improvements
- Simplified decorators module
- Documentation cleanup: removed obsolete development docs

## v0.4.3 (2025-01-03)

### New Features

- **Book Merge**: Combine duplicate book entries into one
  - `ebk book merge <primary_id> <secondary_ids>` - Merge multiple books
  - Preserves all metadata, files, covers, tags, and annotations
  - `--dry-run` to preview changes, `--delete-duplicates` to remove duplicate files

- **Bulk Edit**: Edit multiple books at once
  - `ebk book bulk-edit --ids 1,2,3 --language en --add-tag Work`
  - Select books via `--ids`, `--search`, or `--view`
  - Edit language, publisher, series, tags, subjects, rating, status, favorite

- **Goodreads Export**: Export library for Goodreads import
  - `ebk export goodreads ~/library ~/goodreads.csv`
  - Includes ratings, reading status, bookshelves (tags)
  - Import at goodreads.com/review/import

- **Calibre Export**: Export library for Calibre import
  - `ebk export calibre ~/library ~/calibre.csv`
  - Includes author_sort, identifiers, series info

### Documentation

- Complete documentation overhaul
- Removed intermediate/internal docs (phase summaries, design docs)
- Updated index.md with current features and motivation
- Rewrote quickstart guide with current CLI commands
- Comprehensive import/export guide with all formats
- Updated Python API documentation

### Improvements

- Views now support `--view` flag in all export commands
- OPDS export supports file and cover copying

## v0.3.1 (2025-01-14)

### New Features
- 🔍 **Advanced Search**: Field-specific queries with boolean logic
  - Field searches: `title:`, `author:`, `tag:`, `description:`, `text:`
  - Filter fields: `language:`, `format:`, `rating:`, `favorite:`, `status:`
  - Boolean operators: `AND` (implicit), `OR`, `NOT`/`-prefix`
  - Rating comparisons: `rating:>=4`, `rating:3-5`
  - Phrase searches: `"exact phrase"`
- 📄 **HTML Export Pagination**: 50 books per page with navigation controls
  - URL state tracking for bookmarkable pages
  - Page numbers in URL query parameters
  - Previous/Next buttons with page number links
- 📋 **Cover Copying**: `--copy` flag now copies both files AND covers

### Improvements
- Search parser with FTS5 column-specific queries (`title:term`)
- Author and subject filtering via SQL JOINs (not in FTS table)
- HTML export with URL-based state management (filters, search, page)
- Fixed `ExtractedText.content` attribute name (was incorrectly using `full_text`)
- Added missing `Library.add_subject()` method for metadata enrichment

### Bug Fixes
- Fixed `ebk enrich` command attribute error with extracted text
- Fixed HTML export `--copy` not copying cover images
- Fixed field searches not working (FTS5 column prefixes)

### Documentation
- Comprehensive search guide with all syntax and examples
- Updated README with advanced search features
- Import/export guide with pagination documentation
- Clear notes about HTML export limitations (client-side filtering only)

## v0.3.0 (2025-01-XX)

### New Features
- ✨ Configuration system at `~/.config/ebk/config.json`
- 🤖 LLM provider abstraction with Ollama support (local and remote)
- 🏷️ AI-powered metadata enrichment (tags, categories, descriptions, difficulty assessment)
- 🌐 Enhanced web server with config defaults and auto-open browser
- 📚 Complete documentation overhaul with mkdocs

### Configuration System
- Centralized configuration management with `ebk config` command
- Four configuration sections: `llm`, `server`, `cli`, `library`
- Support for default library path
- Server host, port, and auto-open browser settings
- CLI defaults for verbosity and color output

### LLM Integration
- Abstract `BaseLLMProvider` interface in `ebk/ai/llm_providers/`
- `OllamaProvider` with local and remote support
- `MetadataEnrichmentService` for intelligent metadata generation
- `ebk enrich` command with selective enrichment options
- Support for multiple models and temperature control

### Server Updates
- `ebk serve` now uses config defaults for library path, host, and port
- Optional library path argument (uses config if not specified)
- Auto-open browser feature
- REST API improvements

### Documentation
- New user guides: Configuration, LLM Features, Web Server, CLI Reference
- Updated README with quickstart and modern examples
- Deployed to GitHub Pages

### Breaking Changes
- `ebk serve` library path is now optional (uses config default)
- Some CLI options renamed for consistency (e.g., `--llm-*` prefix)

## Earlier Versions

See [GitHub Releases](https://github.com/queelius/book-memex/releases) for information about earlier versions.
