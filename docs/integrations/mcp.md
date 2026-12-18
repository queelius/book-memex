# MCP Server

book-memex includes a [Model Context Protocol](https://modelcontextprotocol.io/)
(MCP) server that lets LLM clients such as Claude Code work with your library
directly. It follows the memex archive contract v2 (`memex/docs/contract.md`,
C12-C23). Like every `*-memex` archive, it exposes primitives (bounded
read-only SQL, schema introspection, book and passage search, segment
retrieval, URI resolution, a change feed, and writes for notes, reading
sessions and book metadata) and leaves reasoning to the client: no tool wraps
an LLM call, and the archive computes no embeddings.

It requires the `mcp` extra (`pip install -e ".[mcp]"`), which installs the
official MCP Python SDK.

## Starting the server

```bash
book-memex mcp /path/to/library
book-memex mcp                # uses library.default_path from the config
```

`mcp-serve` is the older name of the same command and still works.

The server speaks MCP over **stdio**. Every message from the command and every
log line goes to stderr, so stdout stays a clean JSON-RPC channel.

The server never creates or migrates a library:

- A path without a book-memex `library.db` (a missing directory, a missing
  parent, an empty directory, another SQLite file) is refused on one stderr
  line that names the path and the command that creates a library,
  `book-memex lib init <path>`. The command exits 1 before it speaks MCP and
  creates nothing.
- If the library needs a schema migration, the server refuses to start and
  says so on stderr. Run `book-memex lib migrate <library>` after an upgrade,
  before any client starts the server: it copies `library.db` to
  `<library>/backups/` and then migrates. Copying a multi-GB library takes
  minutes, longer than an MCP client waits for a server to start.

Python callers get the same policy from
`Library.open(path, create=False, migrate=False)`, which
`book_memex.mcp.server.run_server` uses.

## Client configuration

Claude Code (`~/.claude.json` or a project-level `.mcp.json`):

```json
{
  "mcpServers": {
    "book-memex": {
      "command": "book-memex",
      "args": ["mcp", "/path/to/library"]
    }
  }
}
```

If `book-memex` is not on the client's `PATH`, use the absolute path to the
script inside your virtual environment (for example
`/home/you/.venvs/memex/bin/book-memex`).

### Environment

| Variable | Effect |
|----------|--------|
| `BOOK_MEMEX_MCP_HARD_DELETE=1` | Allows `hard=true` on `archive_record` (and the deprecated `delete_*` tools). Off by default. |
| `BOOK_MEMEX_SQL_DEFAULT_LIMIT`, `BOOK_MEMEX_SQL_MAX_LIMIT` | `execute_sql` row bounds (500 and 5000). |
| `BOOK_MEMEX_SQL_MAX_BYTES`, `BOOK_MEMEX_SQL_DEADLINE_S` | `execute_sql` result size (256 KiB) and time (5 s) bounds. |

## Tools

The server registers 21 tools, plus 8 deprecated aliases kept for one release.
Every tool sets `readOnlyHint`, and the write tools set `destructiveHint`
(true when they overwrite or delete authored data). The server's
`serverInfo.version` is the book-memex package version, and its
`instructions` say what the archive holds, its URIs, which tool to call
first, and that book text and notes are untrusted content.

| Group | Tools |
|-------|-------|
| Schema and SQL | `get_schema`, `execute_sql` |
| Records and lifecycle | `get_record`, `get_record_kinds`, `list_changes`, `archive_record`, `restore_record` |
| Search and reading | `search_books`, `search_content`, `get_segments`, `recent_activity`, `library_stats` |
| Marginalia | `add_marginalia`, `list_marginalia`, `update_marginalia` |
| Reading sessions and progress | `start_reading_session`, `end_reading_session`, `list_reading_sessions`, `get_reading_progress`, `set_reading_progress` |
| Book metadata | `update_books` |

Every tool call runs in its own database transaction: a call that fails is
rolled back and the session is released, so one failed call (a constraint
error, `database is locked`) cannot break later calls.

URIs: `book-memex://book/<unique_id>`, `book-memex://marginalia/<uuid>`,
`book-memex://reading/<uuid>`. A position inside a book is a fragment on the
book URI: `#page=<n>`, `#epubcfi(...)`, `#offset=<o>,length=<n>`.

### Schema and SQL

| Tool | Parameters | Returns |
|------|------------|---------|
| `get_schema` | none | Tables and views with DDL, columns (type, time zone, soft delete, change cursor, enums), FTS5 tables and query tips. FTS5 shadow tables and legacy tables are hidden. Call it before `execute_sql`. |
| `execute_sql` | `sql`, `params=None` (a list for `?`, an object for `:name`), `limit=None` | One read-only statement (`SELECT`, `WITH`, `VALUES` or a read `PRAGMA`), through the shared bounded runner (`arkiv.kit.sql.run_readonly`): 500 rows unless `limit` (clamped to 1..5000), 256 KiB of JSON, 5 s. `{columns, rows: [{col: value}], row_count, truncated, reason}`; `truncated: true` means there is more. `PRAGMA database_list` is refused (it returns host paths). `query` and `max_rows` are deprecated aliases of `sql` and `limit`. |

### Records and lifecycle

| Tool | Parameters | Returns |
|------|------------|---------|
| `get_record` | `uri` | The record with `uri`, `kind` and the requested `fragment`; archived records resolve. A book URI with a position fragment adds `segment` (up to 4000 characters there). A book merged into another resolves to the survivor, with `merged_into`. A missing record returns `{"status": "not_found", "uri": ...}`. |
| `get_record_kinds` | none | `{kinds: [{kind, table, id_column, updated_column}]}`. `updated_column` is `changed_at` once `lib migrate` has stamped it, `updated_at` before. |
| `list_changes` | `since=None` (ISO 8601), `limit=500` (1..5000), `cursor=None` | `{upserts: [{uri, kind, updated_at, archived_at}], tombstones: [{uri, kind, deleted_at}], next_cursor, has_more}`, ordered by (time, uri); archived records included. |
| `archive_record` | `uri`, `hard=False` | Soft delete: `{uri, archived_at}`; archiving again keeps the first time. `hard=true` deletes the rows and writes a tombstone (`{uri, deleted: true}`); a book's files stay on disk. It is refused unless the server has `BOOK_MEMEX_MCP_HARD_DELETE=1`; the refusal names the CLI command `book-memex archive --hard <uri>`. A merged-away book URI archives and restores the survivor (the result's `uri` names it), but `hard=true` through it is an error that names the survivor and deletes nothing. |
| `restore_record` | `uri` | `{uri, archived_at: null}`. Restoring a live record changes nothing. |

### Search and reading

Search words match literally and all are required; `raw_fts=true` reads the
query as FTS5 syntax. List and search tools take `limit` and `offset` and
return `has_more` and `next_offset`. Archived records, the reading sessions of
an archived book and notes whose books are all archived stay out of default
results; `include_archived=true` shows them.

| Tool | Parameters | Returns |
|------|------------|---------|
| `search_books` | `query`, `author`, `subject`, `language`, `format`, `reading_status`, `favorite`, `raw_fts=False`, `include_archived=False`, `limit=20` (1..100), `offset=0` | `{books, has_more, next_offset}`. With no query and no filter it lists the library by title. |
| `search_content` | `query`, `book_uri=None`, `raw_fts=False`, `prefix=False`, `include_archived=False`, `limit=20` (1..100), `offset=0` | `{hits, has_more, next_offset}`. Each hit has a snippet and a `uri` with the passage fragment for `get_record`. |
| `get_segments` | `book_uri`, `segment_type=None`, `start_index=None`, `limit=10` (1..50), `offset=0`, `max_chars=60000` (1000..200000), `text_offset=0`, `include_archived=False` | A book's text segment by segment (EPUB chapters, PDF pages, a TXT file). A cut segment has `truncated: true`; `next_offset` / `next_text_offset` say where to continue. `book_id` is a deprecated alias of `book_uri`. |
| `recent_activity` | `since=None`, `kinds=None` (`book`, `marginalia`, `reading`), `include_archived=False`, `limit=50` (1..200), `offset=0` | `{events, has_more, next_offset}`, newest first. |
| `library_stats` | none | Counts of live and archived books, files by format, languages, reading status, notes by scope and sessions, and text-index coverage. |

### Marginalia

| Tool | Parameters | Notes |
|------|------------|-------|
| `add_marginalia` | `target_uris` (0 or more book URIs), `body`, `highlighted_text`, `page_number`, `position`, `category`, `color`, `pinned` | No target: a collection note; one book with `page_number` or `position`: a highlight; one book without: a book note; several: a cross-book note. Returns the note with its `id` and `uri`. `book_uris` and `content` are deprecated aliases. |
| `list_marginalia` | `target_uri=None`, `since=None`, `scope=None`, `include_archived=False`, `limit=50` (1..200), `offset=0` | One book's notes in reading order, or all notes, most recently changed first (before contract v2 a call without a target listed collection notes only; that is now `scope=collection_note`). `book_id` is a deprecated alias of `target_uri`. |
| `update_marginalia` | `id_or_uri`, `body`, `highlighted_text`, `category`, `color`, `pinned`, `page_number`, `position`, `target_uris` | Only the fields given change; `target_uris` replaces the linked books. `uuid` and `content` are deprecated aliases. |

Notes are archived, restored and hard-deleted through `archive_record` and
`restore_record`.

### Reading sessions and progress

| Tool | Parameters | Notes |
|------|------------|-------|
| `start_reading_session` | `book_uri`, `start_anchor=None` | Anchor is a CFI or page dict. |
| `end_reading_session` | `uuid` (or URI), `end_anchor=None` | Idempotent. |
| `list_reading_sessions` | `book_uri=None`, `since=None`, `include_archived=False`, `limit=50` (1..200), `offset=0` | Newest first; one book's or all. |
| `get_reading_progress` | `book_uri` | Anchor and percentage, or nulls. |
| `set_reading_progress` | `anchor`, `book_uri`, `percentage=None`, `force=False` | Refuses to go backwards unless `force=true`. |

`book_id` is a deprecated alias of `book_uri` on all five.

### Book metadata

`update_books(updates)` takes `{<book id or book URI>: {field: value, ...}}`:

- **Scalar fields**: `Book` and `PersonalMetadata` columns (for example
  `title`, `language`, `rating` 0-5, `reading_status` one of unread, reading,
  read, abandoned, `reading_progress` 0-100, `favorite`). Date-time columns
  take ISO 8601 strings; times with an offset are stored as UTC.
  `archived_at` and `changed_at` are refused: archive and restore go through
  `archive_record` / `restore_record` (which keep the first archive time),
  and `changed_at` is the change cursor the archive sets on every write.
- **Collection operations**: `add_tags` / `remove_tags`, `add_authors` /
  `remove_authors`, `add_subjects` / `remove_subjects` (lists of strings).
- **Merge**: `{"merge_into": <book id or URI>}` merges the book into that one;
  it cannot be combined with other fields. The merged book's URI then
  resolves to the survivor (`get_record` adds `merged_into`).

```json
{
  "42": {"rating": 5.0, "add_tags": ["favorites", "technical/python"]},
  "book-memex://book/abc123": {"merge_into": 42}
}
```

Returns `{"updated": [...], "errors": {key: "message"}}`, keyed as the caller
keyed them. Each book's changes run in their own savepoint: a book is listed
under `updated` only once its changes were written, and a failing book is
rolled back without affecting the others.

### Deprecated aliases

Kept for one release; each logs a deprecation once per process and its
description names the replacement.

| Alias | Use instead |
|-------|-------------|
| `get_marginalia` | `get_record` |
| `delete_marginalia` | `archive_record` |
| `restore_marginalia` | `restore_record` |
| `delete_reading_session` | `archive_record` |
| `restore_reading_session` | `restore_record` |
| `search_book_content` | `search_content(book_uri=...)` |
| `search_library_content` | `search_content` |
| `get_segment` | `get_segments` |

## Architecture

The server lives in `book_memex/mcp/`:

- `server.py`: creates the server with the official SDK (`mcp.server.FastMCP`),
  registers the tools (each wrapped to roll back on error and release the
  session after the call), and runs stdio. `run_server` opens the library with
  `Library.open(path, create=False, migrate=False)`.
- `tools.py`: the `*_impl` tool implementations. They sit on the same service
  layer (`MarginaliaService`, `ReadingSessionService`, `services/content_search`,
  `services/book_search`, `services/changes`, ...) as the REST API and the CLI,
  so the surfaces expose matching operations and serialization. The CLI's
  `archive` and `restore` commands call `archive_record_impl` and
  `restore_record_impl`.
- `schema.py`: builds the `get_schema` result (contract C14).
- `sql_executor.py`: `run_sql`, the C12 envelope over `arkiv.kit.sql.run_readonly`
  with `SqlBounds`.

## See also

- [Integrations overview](index.md)
- [Architecture](../development/architecture.md)
- [CLI Reference](../user-guide/cli.md)
