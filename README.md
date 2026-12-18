# book-memex

> Renamed from `ebk` (previous name). The `ebk` CLI entrypoint is still available
> as a deprecation shim and will be removed in the release after v1.

**book-memex** is an eBook library manager and the book-domain archive of the
`*-memex` personal-data ecosystem. It stores book metadata, per-segment content,
reading marginalia (highlights and notes), and reading sessions in a SQLAlchemy +
SQLite database with FTS5 full-text search. It ships a Typer CLI, a fluent Python
API, a FastAPI web server with a browser-based EPUB/PDF reader, an MCP server for
LLM access, and exporters (arkiv JSONL, HTML, OPDS, and more).

## Why this exists

Much of what a person thinks starts in a book. The traces of that reading are
easy to lose: highlights stay locked in a vendor's app, notes end up on scraps
of paper, and a remembered passage cannot be found again. book-memex keeps the
library you own (the files and their metadata) together with what you leave
while reading: highlights, notes in the margin, reading sessions, and where you
stopped. It is one SQLite file next to the book files, with a browser reader
and full-text search over every page.

It is a separate archive because reading has its own shape: positions inside
long texts, one work in several formats, years of rereading, and its own
sources, such as Calibre libraries, OPDS catalogs and loose files. Every book,
note and reading session has a stable `book-memex://` URI, and a fragment can
point inside a book (`#page=47`, an EPUB CFI, or a byte range in a text file).
A memex trail can therefore cite page 47 of a book next to the conversation or
email it led to. An agent can search the text of every book, read the passage
behind a highlight, and add notes back.

It is a thin domain archive by design: it stores and exposes books and reading
data. It does **not** call a model, compute embeddings or run semantic search;
that belongs to the `memex` federation layer (see `~/github/memex/CLAUDE.md`).
The RAG-ready MCP surface (per-segment FTS5 search, URI resolution, SQL) is what
the federation consumes. Zotero and Readwise also keep highlights, for papers
and for e-reader exports. book-memex differs in keeping the book files and the
reading record together, locally, under the shared memex contract. One gap
remains: a highlight stores its position and the highlighted text, but not the
text around it, so nothing re-anchors it if text extraction changes. The W3C
Web Annotation model's quote selectors are the known way to fix that.

---

## Table of Contents

- [Features](#features)
- [Installation](#installation)
- [Quick Start](#quick-start)
- [CLI Usage](#cli-usage)
- [Browser Reader](#browser-reader)
- [Marginalia and Reading Sessions](#marginalia-and-reading-sessions)
- [MCP Server](#mcp-server)
- [Python API](#python-api)
- [Search Syntax](#search-syntax)
- [Architecture](#architecture)
- [Development](#development)
- [Contributing](#contributing)
- [License](#license)

---

## Features

- **SQLAlchemy + SQLite backend** with a normalized schema and FTS5 full-text search.
- **Durable, URI-addressable records**: `book-memex://book/<unique_id>`,
  `book-memex://marginalia/<uuid>`, `book-memex://reading/<uuid>`.
- **Soft delete** across marginalia, reading sessions, and (schema-ready) other
  record kinds; hard delete is opt-in.
- **Text extraction and per-segment indexing**: PyMuPDF (with pypdf fallback) for
  PDFs, ebooklib for EPUBs, plus plaintext. Segments are anchored (EPUB CFI, PDF
  page+bbox, plaintext byte offset) and searchable via `book_content_fts`.
- **Hash-based deduplication**: SHA-256 file hashing. Same file is skipped; the
  same book in a different format is added as an additional format. A file of a
  soft-deleted book is reported as an archived duplicate; the book stays archived.
- **Cover extraction** and thumbnail generation.
- **FastAPI web server** with a REST API and a browser-based EPUB/PDF reader.
- **Marginalia and reading sessions**: URI-addressable highlights, notes, and
  reading-progress tracking, over both REST and MCP.
- **Exporters**: arkiv JSONL (the ecosystem interchange format), self-contained
  HTML catalog and single-file HTML app, OPDS, CSV/JSON, Goodreads, Calibre,
  and an echo/longecho directory.
- **MCP server** following the memex archive contract v2: bounded read-only
  `execute_sql`, `get_schema`, `get_record` (with text at a page, EPUB CFI or
  byte offset), book and passage search, notes, reading sessions and
  archive/restore for every record kind.

---

## Installation

```bash
pip install book-memex
```

### From source

```bash
git clone https://github.com/queelius/book-memex.git
cd book-memex
pip install .
```

### Optional extras

```bash
pip install book-memex[mcp]    # MCP server (official MCP Python SDK)
pip install book-memex[server] # `serve` web UI, REST API, OPDS catalog and reader
pip install book-memex[similarity] # book-similarity utilities (`book similar`)
pip install book-memex[docs]   # documentation tooling
pip install book-memex[dev]    # development + test dependencies
pip install book-memex[all]    # mcp + server + similarity
```

> Requires Python 3.10+.

---

## Quick Start

```bash
# 1. Create a library
book-memex lib init ~/books

# 2. Add books (source path first, then the library path)
book-memex import add book.pdf ~/books --title "My Book" --authors "Some Author"
book-memex import folder ~/Downloads/ebooks ~/books        # bulk import a directory
book-memex import calibre ~/Calibre\ Library ~/books       # import a Calibre library

# 3. Search (query first, then the library path)
book-memex query search "title:python rating:>=4" ~/books

# 4. Browse in the web UI (and open the reader)
book-memex serve ~/books
# visit http://localhost:8000  (reader at /read/{book_id})
```

`book-memex serve` binds a loopback host by default (an empty `--host` also
means `127.0.0.1`). The REST API is UNAUTHENTICATED and includes destructive
operations, so binding a non-loopback host requires `--allow-remote` and prints
a warning. Do not expose it to an untrusted network. Without `--allow-remote`
the server also rejects requests whose `Host` header is not a loopback name
(DNS rebinding). In both modes a state-changing request (POST, PUT, PATCH,
DELETE) that carries a foreign `Origin` header is rejected, so other web pages
cannot drive the API. Clients that send no `Origin` (curl, scripts, e-readers)
and every GET, including OPDS feeds, are unaffected.

---

## CLI Usage

The CLI is a tree of sub-apps: `book-memex <group> <command>`.

```bash
# Library lifecycle
book-memex lib init|migrate|repair-content|journal-mode|backup|restore|check

# Import
book-memex import add|folder|calibre|isbn|url|opds|arkiv

# Export
book-memex export json|csv|html|html-app|opds|goodreads|calibre|arkiv|echo

# Per-book operations
book-memex book info|status|progress|open|read|rate|favorite|tag|edit|delete|restore|merge|bulk-edit|similar|export|purge
book-memex book review add|list|show|edit|delete        # nested: structured reviews

# Notes / marginalia (also available over MCP)
book-memex note add|list|extract|export

# Any record by URI (book, note, reading session): soft delete, hard delete, restore
book-memex archive <uri> [--hard]
book-memex restore <uri>

# Tags
book-memex tag list|tree|add|remove|rename|delete|stats

# Reading queue
book-memex queue list|add|remove|move|clear|next

# Saved views (the views DSL)
book-memex view create|list|show|edit|add|remove|set|unset|export|import|delete

# Query
book-memex query search "<query>" [--strict]   # --strict: an unknown field: is an error (exit 2)
book-memex query list [--archived]   # --archived: soft-deleted books only
book-memex query stats
book-memex query sql "SELECT ..."    # read-only connection, --limit caps rows (default 1000)

# Content extraction / indexing
book-memex extract
book-memex reindex-content
book-memex reindex-metadata

# Configuration (flag-based)
book-memex config --show
book-memex config --init
book-memex config --server-host 127.0.0.1 --server-port 8080 --library-path ~/books

# Servers
book-memex serve [LIBRARY]          # FastAPI web UI + reader (needs the server extra)
book-memex mcp [LIBRARY_PATH]       # MCP server over stdio (alias: mcp-serve)

# Version and paths
book-memex about
```

The configuration file is `$XDG_CONFIG_HOME/book-memex/config.json`
(default `~/.config/book-memex/config.json`). An existing pre-rename
`~/.config/ebk/config.json` or `~/.ebk/config.json` is still used when the new
file does not exist; nothing is moved.

### Opening a library and upgrading

Only `lib init` and the `import` commands create a library; every other
command (including `serve` and `mcp`) refuses a path without a `library.db`
and creates nothing there. `mcp` says so on one stderr line (the path and
`book-memex lib init <path>`) and exits 1 before it speaks MCP. In Python,
`Library.open(path, create=False, migrate=False)` applies the same policy;
the defaults still create and migrate.
After an upgrade, run `book-memex lib migrate <library>`: it first copies
`library.db` to `<library>/backups/library.pre-migrate-<UTC time>.db` with the
SQLite backup API (after a free-space check), then applies pending
migrations. Other CLI commands that find a pending migration take the same
copy before they migrate. `serve` and `mcp` refuse to start until
`lib migrate` has run, because the copy can take minutes on a large library.
`--no-backup` skips the copy for `lib migrate`. A copy is written under a
`.partial` name and renamed when complete, so an interrupted one is never
mistaken for a backup.

### Deleting, restoring and backing up

- `book delete <id>` archives a book (soft delete): it disappears from
  listings, search, views, exports and OPDS, but keeps its files, notes and
  reading history. `book restore <id>` brings it back; `query list --archived`
  lists archived books. `book delete <id> --hard` removes the row for good
  (`--delete-files` also removes its files).
- `archive <uri>` and `restore <uri>` do the same for any record by URI:
  a book, a note (`book-memex://marginalia/<uuid>`) or a reading session
  (`book-memex://reading/<uuid>`). `archive --hard <uri>` deletes it for good
  after a confirmation (`-y` skips it) and writes a tombstone. It is the
  CLI's hard delete for notes and reading sessions. The URI of a book merged
  into another archives or restores the survivor (the output names it), but
  `--hard` refuses it: the survivor holds both books' files and notes, so a
  hard delete takes the survivor's own URI.
- `book purge` needs at least one filter (`--no-files`, `--language`,
  `--unread`, `--max-rating`, ...). It is a dry run by default; `--execute`
  archives the matches, `--execute --hard` deletes them.
- `lib backup` snapshots `library.db` through the SQLite backup API, so a
  backup taken while `serve` or `mcp` is writing is still consistent.
- `lib restore <backup> <target>` extracts into a temporary directory next
  to the target and checks the database before touching anything. An
  existing target needs `--force` and is renamed to
  `<target>.bak-<timestamp>`, not deleted.
- `lib migrate` applies pending schema steps. The heavy ones (rebuilding an
  FTS index, backfilling a column, dropping the unused `concepts`,
  `book_concepts` and `concept_relations` tables) never run when a library
  is opened; this command runs them after a free-space check and one
  backup-API snapshot in `<library>/backups/` (`--no-backup` skips it).
  Until then everything keeps working on the older schema. The concept
  tables are dropped only when all three are empty; otherwise the step stops
  with their row counts and drops nothing.
- A library that still keeps its passage index in the legacy `text_chunks`
  table (opening it logs a warning) needs the content repair:
  `book-memex lib repair-content <library>`. It re-extracts every file, can
  be stopped and rerun (`--limit N` for a bounded batch), and skips files
  that are already current; `--status` reports what is pending.
  `--finalize` then drops the legacy table and compacts the database (stop
  `serve` and `mcp` first). `python -m book_memex.services.content_repair`
  is the same command.
- `lib check --verify-hashes` re-reads every file and compares it with the
  hash stored at import. `lib check --identity` reports books whose id no
  longer matches the generator, and books that older imports may have
  merged: several files of one format, or an author or title such as
  "home" or "tmp" taken from a file path. Nothing is changed automatically.

### Exports and privacy

`export echo` is a publication by default: archived books are left out and
`library.db` is not included. `--db` adds the database as a private recovery
snapshot, and the bundle README says which profile it is. `export echo --view
<name>` writes only the view's books and never includes `library.db`. Exported times are UTC in one
form, `YYYY-MM-DDTHH:MM:SS.ffffffZ`. Archived books and notes that
only point at archived books are left out of `html-app`, `html`, `json`,
views and OPDS. `export arkiv` is the interchange format: it keeps every
live note, with links to archived books removed.

### Terminal output

Book metadata comes from files and feeds the library does not control. When
the CLI shows a title, name, path, tag or note, control characters (escape
sequences, C1 controls) appear as `�`, and in one-line fields so do newlines
and bidi overrides; text in square brackets is shown as written. Commands
that print JSON, CSV, BibTeX, YAML or an export to stdout print it unchanged
when stdout is a file or a pipe: `book export 42 > book.json` holds the
bytes `book export 42 -o book.json` writes, plus a final newline. On an
interactive terminal the same output shows control and bidi characters as
`�`; redirect it or use `-o` to get the exact bytes.

---

## Browser Reader

`book-memex serve` exposes a browser-based reader at `/read/{book_id}` for EPUB
and PDF, with highlight capture, reading-progress sync, and three themes (light,
dark, sepia). The reader libraries (EPUB.js, JSZip, PDF.js and its worker) are
vendored under `book_memex/server/static/vendor/` and served locally, so the
running instance needs no CDN or internet access. DRM-protected books cannot be
rendered. The web UI and the reader send a Content-Security-Policy that allows
no inline script, so markup smuggled into book metadata cannot run.

---

## Marginalia and Reading Sessions

Marginalia are free-form, URI-addressable notes and highlights attachable to one
or more books (or to no book, as a collection note). Reading sessions track
reading events with start/end anchors, and per-book reading progress is stored on
`personal_metadata`. All of these are exposed over both the REST API
(`/api/marginalia`, `/api/reading/sessions`, `/api/reading/progress`) and MCP, and
all participate in soft delete so their URIs survive re-imports and round-trips
through other archives.

---

## MCP Server

```bash
book-memex mcp ~/books
```

Configure in `.mcp.json`:

```json
{"mcpServers": {"book-memex": {"command": "book-memex", "args": ["mcp", "/path/to/library"]}}}
```

The MCP surface follows the memex archive contract v2 (`memex/docs/contract.md`):

- `execute_sql`: one read-only statement (`SELECT`, `WITH`, `VALUES`, read
  `PRAGMA`s), at most 500 rows by default (`limit` up to 5000), 256 KiB and
  5 s. Results are `{columns, rows: [{column: value}], row_count, truncated,
  reason}`. `get_schema` describes the tables and columns (time zones, soft
  delete, enums) and hides FTS5 internals and legacy tables.
- `get_record(uri)` resolves `book-memex://book/<id>`, `marginalia/<uuid>` and
  `reading/<uuid>`, archived records included; a missing record returns
  `{"status": "not_found", "uri": ...}`. The URI of a book merged into another
  still resolves: the survivor comes back with `merged_into`. A book URI with `#page=<n>`,
  `#epubcfi(...)` or `#offset=<o>,length=<n>` also returns the text there.
  `get_record_kinds` lists the kinds and each one's change-cursor column.
  `list_changes(since, limit, cursor)` lists what was written at or after a
  time: books, notes and sessions (archived ones included) and the
  tombstones of hard deletes, ordered by time, with a cursor to continue.
- `search_books`, `search_content` (passages, library-wide or within one
  book), `get_segments` (a book's text, bounded by segments and characters),
  `recent_activity` and `library_stats`. Search words match literally;
  `raw_fts=true` opts into FTS5 syntax. Lists take `limit` and `offset` and
  return `has_more` and `next_offset`. Archived records stay out of default
  results, and so do the reading sessions of an archived book and notes
  whose books are all archived; `include_archived=true` shows them.
- `add_marginalia`, `list_marginalia`, `update_marginalia`;
  `start_reading_session`, `end_reading_session`, `list_reading_sessions`,
  `get_reading_progress`, `set_reading_progress`; `update_books`; and
  `archive_record` / `restore_record` for books, notes and sessions.
  `list_marginalia` without `target_uri` lists every note, most recently
  changed first; before contract v2 it listed collection notes only, which
  is now `scope=collection_note`. `update_books` edits metadata but not `archived_at` or `changed_at`
  (archive and restore go through `archive_record` / `restore_record`).
  Hard delete over MCP (`hard=true`) is refused unless the server runs with
  `BOOK_MEMEX_MCP_HARD_DELETE=1`; the CLI keeps `book-memex archive --hard <uri>`
  (any kind) and `book-memex book delete <id> --hard`. Hard deletes leave a row in
  `tombstones` (`uri`, `kind`, `deleted_at`). `BOOK_MEMEX_SQL_DEFAULT_LIMIT`,
  `BOOK_MEMEX_SQL_MAX_LIMIT`, `BOOK_MEMEX_SQL_MAX_BYTES` and
  `BOOK_MEMEX_SQL_DEADLINE_S` change the `execute_sql` bounds.

The older tool names (`get_marginalia`, `delete_marginalia`,
`restore_marginalia`, `delete_reading_session`, `restore_reading_session`,
`search_book_content`, `search_library_content`, `get_segment`) remain for one
release as deprecated aliases. Per the ecosystem contract, the archive exposes
retrieval primitives and does not wrap LLM calls or compute embeddings.

---

## Python API

```python
from pathlib import Path
from book_memex.library_db import Library

lib = Library.open(Path("~/books"))   # "~" is expanded

# Fluent query API
results = (lib.query()
    .filter_by_author("Knuth")
    .filter_by_language("en")
    .order_by("title")
    .limit(20)
    .all())

# Full-text search
hits = lib.search("title:python rating:>=4")
```

---

## Search Syntax

`book-memex query search` and `Library.search()` accept a small query language:

- **Field searches**: `title:Python`, `author:"Donald Knuth"`, `tag:programming`,
  `series:TAOCP`
- **Boolean operators**: implicit `AND`, explicit `OR`, and `NOT` / `-prefix`
  negation
- **Comparisons** (numeric fields): `rating:>=4`, `rating:3-5`
- **Exact filters**: `language:en`, `format:pdf`, `favorite:true`, `status:...`
- **Phrase searches**: `"machine learning"`, also after a field:
  `title:"deep learning"`
- **Grouping**: `(python OR java) tricks`
- FTS5-backed full-text search across titles, descriptions, and extracted text.

Every term is searched as text, punctuation included (`C++`, `self-help`,
`don't`, `3.14`). A negated term excludes books, so `-java` alone lists the
books without it and `tag:programming favorite:true NOT java` works. A
`field:` that is not one of the fields above is searched as text, whole
(`re:invent`, a pasted URL), never dropped; `query search --strict` and
`Library.search(strict=True)` report it as an error instead (the CLI exits 2).

---

## Architecture

See [CLAUDE.md](CLAUDE.md) for the full package map. In brief: `cli.py` (Typer)
and `server.py` (FastAPI) are large and still hold some logic, with shared
pieces in `services/`, `remote_import.py` and `web_security.py`; `library_db.py` holds
the `Library` class and fluent query API; `core/` has DB-free building blocks
(URIs, soft delete, FTS5 sanitizer); `db/` holds the ORM, session setup, and
migrations; `exports/` has one exporter per target. The library directory contains
`library.db`, hash-prefixed `files/`, `covers/thumbnails/` and, after a
migration, `backups/`.

---

## Development

```bash
make setup          # create venv and install all deps
make install-dev    # dev deps only
pytest              # run the test suite (1784 passed, 5 skipped on 2026-12-18)
make lint           # flake8, mypy, pylint
make format         # black, isort
```

---

## Contributing

Issues and pull requests are welcome at
<https://github.com/queelius/book-memex>.

---

## License

MIT. See [LICENSE](LICENSE) and <https://github.com/queelius/book-memex>.
