# MCP Server

book-memex includes a [Model Context Protocol](https://modelcontextprotocol.io/)
(MCP) server that lets LLM clients such as Claude Code work with your library
directly. Like every `*-memex` archive, it exposes primitives (read-only SQL,
schema introspection, FTS5 content search, segment retrieval, URI resolution, and
CRUD on marginalia and reading sessions) and leaves reasoning to the client: no
tool wraps an LLM call, and the archive computes no embeddings.

It requires the `mcp` extra: `pip install -e ".[mcp]"`.

## Starting the server

```bash
book-memex mcp /path/to/library
book-memex mcp                # uses library.default_path from the config
```

`mcp-serve` is the older name of the same command and still works.

The server speaks MCP over **stdio**. Log output goes to stderr so stdout stays a
clean JSON-RPC channel.

The path must be an existing library: the command refuses any other path
rather than creating an empty library there. If the library needs a schema
migration, the server refuses to start and says so on stderr. Run
`book-memex lib migrate <library>` after an upgrade, before any client starts
the server: it copies `library.db` to `<library>/backups/` and then migrates.
Copying a multi-GB library takes minutes, longer than an MCP client waits for
a server to start.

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

## Tools

The server registers 22 tools.

| Group | Tools |
|-------|-------|
| Database | `get_schema`, `execute_sql`, `update_books` |
| Record resolution | `get_record`, `get_record_kinds` |
| Marginalia | `list_marginalia`, `get_marginalia`, `add_marginalia`, `update_marginalia`, `delete_marginalia`, `restore_marginalia` |
| Reading sessions and progress | `start_reading_session`, `end_reading_session`, `list_reading_sessions`, `delete_reading_session`, `restore_reading_session`, `get_reading_progress`, `set_reading_progress` |
| Content search and segments | `search_book_content`, `search_library_content`, `get_segment`, `get_segments` |

Tools that take a marginalia or reading-session `uuid` accept either the bare
UUID or the full `book-memex://...` URI.

Every tool call runs in its own database transaction: a call that fails is
rolled back and the session is released, so one failed call (a constraint
error, `database is locked`) cannot break later calls.

### `get_schema`

Returns the database schema: tables, columns (types, nullability, primary keys),
foreign keys, and ORM relationships. Use it before writing SQL.

**Parameters:** none.

### `execute_sql`

Runs a read-only `SELECT` against the library database.

| Name | Type | Default | Description |
|------|------|---------|-------------|
| `sql` | `str` | required | A `SELECT` statement. Use `?` positional placeholders. |
| `params` | `list` | `None` | Values for the placeholders. |
| `max_rows` | `int` | `1000` | Maximum rows returned. |

**Returns:** `{"columns": [...], "rows": [[...], ...], "row_count": N}`, with
`"truncated": true` when more rows exist, or `{"error": "..."}`.

Read-only access is enforced in three layers: the statement must start with
`SELECT` (SQLite also rejects multiple statements per call), the connection is
opened with `?mode=ro`, and a SQLite authorizer allows only `SELECT`, `READ`, and
`FUNCTION` operations.

### `update_books`

Batch metadata updates: `{book_id: {field: value, ...}, ...}`.

- **Scalar fields**: any column of `Book` or `PersonalMetadata` (for example
  `title`, `language`, `rating`, `reading_status`, `favorite`). Date-time
  columns (`date_started`, `date_finished`, ...) take ISO 8601 strings; times
  with an offset are stored as UTC.
- **Collection operations**: `add_tags` / `remove_tags`, `add_authors` /
  `remove_authors`, `add_subjects` / `remove_subjects` (lists of strings).
- **Merge**: `{"merge_into": target_id}` merges the book into the target; it
  cannot be combined with other fields. Files, identifiers, sessions,
  marginalia links, reviews and view overrides move to the target.

```json
{
  "42": {"rating": 5.0, "add_tags": ["favorites", "technical/python"]},
  "99": {"merge_into": 42}
}
```

**Returns:** `{"updated": [book_id, ...], "errors": {book_id: "message", ...}}`.
Each book's changes are applied in their own savepoint: a book is listed under
`updated` only if its changes were written, and a failing book is rolled back
without affecting the others.

### `get_record`

Resolves a `book-memex://` URI to its record. This is the archive's
record-resolution contract tool, used by the `memex` federation to follow
cross-archive trail steps.

| Name | Type | Description |
|------|------|-------------|
| `uri` | `str` | `book-memex://book/<unique_id>`, `book-memex://marginalia/<uuid>`, or `book-memex://reading/<uuid>`. |

Archived (soft-deleted) records still resolve.

### `get_record_kinds`

Declares the URI kinds this archive resolves and the table and id column behind
each. Part of the `*-memex` archive contract; the federation's conformance checks
use it. **Parameters:** none.

```json
{"kinds": [
  {"kind": "book", "table": "books", "id_column": "unique_id"},
  {"kind": "marginalia", "table": "marginalia", "id_column": "uuid"},
  {"kind": "reading", "table": "reading_sessions", "id_column": "uuid"}
]}
```

### Marginalia tools

| Tool | Parameters | Notes |
|------|------------|-------|
| `list_marginalia` | `book_id=None`, `scope=None`, `include_archived=False`, `limit=50` | With `book_id`, that book's marginalia; without it, collection notes. `scope` is one of `highlight`, `book_note`, `collection_note`, `cross_book_note`. |
| `get_marginalia` | `uuid` | UUID or URI. |
| `add_marginalia` | `book_uris`, `content`, `highlighted_text`, `page_number`, `position`, `category`, `color`, `pinned` | Linked to zero or more books by URI. One book plus a location is a highlight; one book without a location a book note; no books a collection note; several books a cross-book note. |
| `update_marginalia` | `uuid`, `content`, `highlighted_text`, `category`, `color`, `pinned` | Only the fields you pass change. |
| `delete_marginalia` | `uuid`, `hard=False` | Archives by default; `hard=True` deletes irreversibly. |
| `restore_marginalia` | `uuid` | Clears `archived_at`. |

### Reading tools

| Tool | Parameters | Notes |
|------|------------|-------|
| `start_reading_session` | `book_id`, `start_anchor=None` | Anchor is a CFI or page dict. |
| `end_reading_session` | `uuid`, `end_anchor=None` | Idempotent. |
| `list_reading_sessions` | `book_id`, `include_archived=False`, `limit=50` | |
| `delete_reading_session` | `uuid`, `hard=False` | Archives by default. |
| `restore_reading_session` | `uuid` | |
| `get_reading_progress` | `book_id` | Anchor plus percentage. |
| `set_reading_progress` | `book_id`, `anchor`, `percentage=None`, `force=False` | Rejects backward progress unless `force=True`; an unknown `book_id` is a not-found error. |

### Content search and segment tools

These are the RAG-ready surface: they operate on the per-segment
`book_content` table (EPUB chapters, PDF pages, plaintext files). Segments of
soft-deleted books or files are hidden unless `include_archived=True`.

| Tool | Parameters | Notes |
|------|------------|-------|
| `search_book_content` | `book_id`, `query`, `limit=20`, `advanced=False`, `include_archived=False` | FTS5 search within one book. Returns ranked snippets, each with its anchor and a pre-built URI fragment. Queries are sanitized against FTS5 operator injection unless `advanced=True`. |
| `search_library_content` | `query`, `limit=20`, `advanced=False`, `include_archived=False` | Same, across all books; hits include `book_uri`. |
| `get_segment` | `book_id`, `segment_type`, `segment_index`, `include_archived=False` | One segment's full text, anchor, and extractor version. |
| `get_segments` | `book_id`, `limit=50`, `offset=0`, `include_archived=False` | Paginated segments with full text, ordered by `segment_index`. |

## Architecture

The server lives in `book_memex/mcp/`:

- `server.py`: creates the FastMCP instance, registers the tools (each wrapped
  to roll back on error and release the session after the call), runs stdio.
- `tools.py`: the `*_impl` tool implementations. They sit on the same service
  layer (`MarginaliaService`, `ReadingSessionService`, ...) as the REST API, so the
  two surfaces expose matching operations and serialization. Content search uses
  `services/content_search.py`.
- `sql_executor.py`: `ReadOnlySQLExecutor`, the three-layer read-only SQL runner.

## See also

- [Integrations overview](index.md)
- [Architecture](../development/architecture.md)
- [CLI Reference](../user-guide/cli.md)
