# Library Management

How a library is laid out on disk, how to keep it healthy, and the tools for
organizing books and annotations.

## Library layout

```
my-library/
├── library.db          # SQLite database (metadata, marginalia, sessions, FTS5 indexes)
├── files/              # ebook files, stored by SHA-256 hash prefix
│   └── 13/13778420....epub
└── covers/             # cover images
    └── thumbnails/
```

`library.db` holds the books and their authors, subjects, identifiers, files,
covers, tags, personal metadata (rating, favorite, reading status, progress),
reviews, marginalia, reading sessions, views, and per-segment book content
(`book_content`), plus two FTS5 indexes: `books_fts` (metadata and extracted text)
and `book_content_fts` (segments).

## Lifecycle and maintenance

```bash
book-memex lib init ~/my-library               # create
book-memex lib migrate ~/my-library --check    # list pending schema migrations
book-memex lib migrate ~/my-library            # snapshot library.db, then apply them
book-memex lib check ~/my-library              # missing/orphan files, books without files
book-memex lib check ~/my-library --verify-hashes  # also re-hash every file
book-memex lib check ~/my-library --fix        # remove orphan DB entries
book-memex lib check ~/my-library --identity   # durable-ID drift and merge report
book-memex lib backup ~/my-library -o backup.tar.gz
book-memex lib restore backup.tar.gz ~/restored-library
book-memex lib restore backup.tar.gz ~/my-library --force   # old library kept as .bak
```

`lib backup` snapshots the database through the SQLite backup API, so a backup
taken while `serve` or `mcp` is writing is still consistent. `lib
restore` extracts into a temporary directory next to the target and checks the
database with `PRAGMA integrity_check` before it touches anything. With
`--force`, an existing library is renamed to `<name>.bak-<timestamp>`, never
deleted; delete that directory yourself once the restored library looks right.
A backup stored inside the target library is refused.

`lib check --identity` changes nothing. It lists books whose stored id no
longer matches the generator, and books that older imports may have merged:
two files of one format, or an author or title such as `home` or `tmp` that
was taken from a file path.

### Opening a library, and migrations

Only `lib init` and the `import` commands create a library. Every other
command, `serve` and `mcp` included, refuses a path that holds no
`library.db` (or whose `library.db` has no `books` table), so a mistyped path
no longer turns a directory into an empty library.

After an upgrade that adds a schema migration, run `lib migrate` yourself:

```bash
book-memex lib migrate ~/my-library --check   # what is pending
book-memex lib migrate ~/my-library           # snapshot, then apply
```

Before it applies anything, `lib migrate` copies `library.db` with the SQLite
backup API to `<library>/backups/library.pre-migrate-<UTC time>.db`, after
checking that the disk has room for it (the database size plus 64 MiB).
`--no-backup` skips the copy. Other CLI commands that open a library with a
pending migration take the same snapshot first and then migrate. `serve` and
`mcp` do not: they refuse to start and tell you to run `lib migrate`, because
the copy can take minutes on a large library and an MCP client gives up on a
server that is slow to start. If there is not enough space, the command stops
and changes nothing. The copy is written as `<name>.db.partial` and renamed
when complete; an interrupted copy is removed, or (after a hard kill) cleared
by the next snapshot.

Snapshots are never deleted automatically, and `lib backup` does not include
the `backups/` directory. To go back, stop `serve` and `mcp`, then copy the
snapshot over `library.db`.

### Rebuilding indexes

```bash
book-memex reindex-metadata --all -L ~/my-library   # books_fts (title/description)
book-memex reindex-content --all -L ~/my-library    # book_content segments
book-memex extract 42 -L ~/my-library               # re-run the segment extractor for one book
```

## Durable IDs and URIs

Every book has a stable `unique_id` produced by a canonical generator (check for
drift with `lib check --identity`), and marginalia and reading sessions have UUIDs. These IDs survive re-imports and arkiv round trips, so
references to them stay valid:

```
book-memex://book/<unique_id>
book-memex://marginalia/<uuid>
book-memex://reading/<uuid>
```

Positions inside a book are URI fragments on the book, not separate records:
`#epubcfi(...)` for EPUB locations, `#page=47` for PDF pages.

## Soft delete

Deleting is non-destructive by default. `book-memex book delete 42` sets the
book's `archived_at` timestamp: it disappears from default listings, search,
views, OPDS and every export, but its files, reading sessions, ratings,
identifiers, and marginalia are kept, and its URI still resolves (for example
through the MCP `get_record` tool). Physical removal is opt-in:

```bash
book-memex book delete 42                  # archive (soft delete)
book-memex query list --archived           # list archived books
book-memex book restore 42                 # bring an archived book back
book-memex book delete 42 --hard           # remove the row and its children
book-memex book delete 42 --delete-files   # remove the row and unlink files
```

`book delete --hard` also works on a book that is already archived. The REST
API offers the same: `DELETE /api/books/{id}` (add `?hard=true` to delete for
good) and `POST /api/books/{id}/restore`.

Notes that point only at archived books are left out of published exports
(`html-app`, `html`, `json`); `export arkiv` keeps the note text and drops the
link to the archived book. Collection notes (not linked to any book) are always
exported.

Marginalia and reading sessions follow the same rule through the REST API and
MCP tools (archive by default, `hard=true` to delete, plus `restore`).

`book-memex book purge` works on many books at once by filter criteria. It
needs at least one criterion, is a dry run unless you pass `--execute`, and
archives by default; `--hard` deletes the rows and `--hard --delete-files`
also removes the files. See [Batch Operations](../advanced/batch-operations.md#purging).

## Tags

Tags are hierarchical, slash-separated paths, separate from the subjects that come
from book metadata:

```bash
book-memex tag add 42 Work/Projects/2024 ~/my-library -d "2024 project books"
book-memex tag tree ~/my-library
book-memex tag list ~/my-library -t Work -s     # Work and everything under it
book-memex tag rename Work/Old Work/Archive ~/my-library
book-memex tag delete Work/Archive ~/my-library -r
book-memex tag stats ~/my-library
```

`book-memex book tag 42 --tags "to-read,programming"` manages simple personal tags
on a single book.

## Views

Views are named, composable subsets of the library, evaluated live. They can be
defined from simple filters, a read-only SQL query, or a YAML definition using the
views DSL (selectors, set operations, transforms, ordering). Views never modify
books; per-view overrides (`view set`) change only how a book appears inside that
view.

```bash
book-memex view create python -L ~/my-library --subject Python
book-memex view create best -L ~/my-library --rating-gte 4 --description "My best books"
book-memex view create english -L ~/my-library --sql "SELECT id FROM books WHERE language = 'en'"
book-memex view create complex -L ~/my-library --from-file my-view.yaml

book-memex view list -L ~/my-library
book-memex view show python -L ~/my-library --limit 50
book-memex view add python 42 -L ~/my-library
book-memex view set python 42 -L ~/my-library --title "Better Title" --position 1
book-memex view export python -L ~/my-library -o python.yaml
```

Built-in views are always available and their names are reserved: `all`,
`favorites`, `reading`, `completed`, `unread`, `recent`, `top-rated`.
Use `--view NAME` on `query list` and on most `export` commands to work with one
view.

A `--sql` view runs its query on a read-only connection, one `SELECT` or
`WITH` statement. Through the web API (`serve`) each such query gets 5 seconds;
a slower one is an error there, so narrow it or use it from the CLI, which runs
it to completion. `export html` leaves a view that fails out of the sidebar and
says so on stderr.

## Personal metadata and the reading queue

```bash
book-memex book rate 42 --rating 4.5
book-memex book favorite 42
book-memex book status 42 --set reading
book-memex book progress 42 --set 60
book-memex book review add 42 -c "Key points: ..." --type summary

book-memex queue add 42 --position 1
book-memex queue list
book-memex queue move 42 3
book-memex queue next
```

## Marginalia

Marginalia are free-form notes and highlights. Each one has a UUID and URI and is
classified by what it is attached to:

| Scope | Attached to |
|-------|-------------|
| `highlight` | one book, with a location (page or position) |
| `book_note` | one book, no location |
| `cross_book_note` | two or more books |
| `collection_note` | no book |

```bash
book-memex note add 42 --content "Great explanation of recursion"
book-memex note add 42 --highlight "To iterate is human" --content "Nice line" --page 12
book-memex note add 0 --content "Find a good intro to category theory" --category wishlist
book-memex note list 42
book-memex note extract 42          # import annotations embedded in the PDF/EPUB
book-memex note export 42 -f json -o notes.json
```

Highlights made in the [browser reader](server.md#browser-reader) are stored as
marginalia too. Cross-book notes, editing, archiving, and restoring are available
through the REST API and the [MCP tools](../integrations/mcp.md).

## See also

- [CLI Reference](cli.md)
- [Import/Export](import-export.md)
- [Batch Operations](../advanced/batch-operations.md)
