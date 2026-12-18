# Design note: one tag model, and reviews as marginalia

Status: proposal, no code yet (December 2026). It covers audit findings
book-B-B17 and book-B-B19. Both fixes need a schema migration, so they
belong with the database work (book-memex track A), behind
`book-memex lib migrate`, which snapshots the library first.

Anchor: written against commit `fc15ad8`. To see what has changed since:

```bash
git diff fc15ad8..HEAD -- book_memex/db/models.py book_memex/server.py \
    book_memex/services/tag_service.py book_memex/library_db.py
```

## Tags: two models today

There are two unrelated tag stores.

| Store | Shape | Read and written by |
|-------|-------|---------------------|
| `PersonalMetadata.personal_tags` | JSON list of strings on the book's personal row | REST (`PATCH /api/books/{id}` `tags`), the web UI, `book tag`, `book info`, `export html`, `export json`, `export csv`, the Goodreads and Calibre CSV exports |
| `Tag` + `book_tags` | Hierarchical paths (`Reference/Programming/Python`), one row per tag | the `tag` CLI group, `TagService`, arkiv export and import, `export html-app`, `export echo`, MCP |

A tag set in the web UI is missing from the arkiv bundle and from the
html-app export. It is lost on an arkiv round trip. A tag set with
`tag add` is invisible in the web UI.

### Proposal

Keep `Tag` as the only model. It has the richer shape and is already the one
the ecosystem surfaces use (arkiv, MCP).

1. Migration (explicit, after a snapshot): for every book, add each
   `personal_tags` string to the book's `Tag` set with `TagService`. Leave
   the `personal_tags` column in place and stop writing it, so code on the
   previous schema still runs. Drop it in a later release, after an
   emptiness check.
2. REST: `PATCH /api/books/{id}` with `tags` replaces the book's `Tag` set.
   `GET` returns tag paths. The web UI needs no change, because it already
   sends and shows plain strings.
3. `book tag` writes `Tag`; `book info`, `export html`, `export json` and the
   CSV exports read it.
4. A test sets a tag over REST and finds it in the arkiv bundle and the
   html-app export, and the reverse.

### Questions for Alex

- Does a `/` in a web-UI tag mean hierarchy? Treating `a/b` as the path
  `a` > `b` matches the CLI. The alternative is to escape it as a flat name.
- Should a tag that differs only by case merge with an existing path?
  `Tag.path` is unique and case-sensitive today.

## Reviews: authored text with no guarantees

`Review` rows hold a title, markdown text, their own 1-5 rating, a type
(`personal`, `summary`, `critique`, `notes`) and a visibility flag. They
are written only by `book review` in the CLI. They have an integer id only,
with no uuid, no URI kind, and no `archived_at`.
They are absent from arkiv, html-app, REST and MCP. A hard delete or purge
of the book deletes them by cascade. So reviews are the one kind of
authored writing in the library that cannot be cited from a trail and
does not survive a round trip.

### Options

**A. Fold reviews into marginalia (recommended).** A review becomes a
book-scoped `Marginalia` row with `category = 'review'`. Marginalia already
has everything the contract asks for: a uuid and the
`book-memex://marginalia/<uuid>` URI, soft delete, arkiv export and
`--merge`, MCP tools, and orphan survival (deleting a book removes only the
`marginalia_books` link row; the note stays). Field mapping:

| Review | Marginalia |
|--------|-----------|
| `content` | `content` |
| `title` | first line of `content` as a markdown heading (`# Title`) |
| `review_type` | `category` = `review`, or `review:<type>` to keep the type |
| `rating` | the book's `PersonalMetadata.rating` if that is empty; otherwise kept in the text as `Rating: N/5` |
| `visibility` | dropped (nothing reads it; everything is private) |
| `created_at`, `updated_at` | kept |

The migration copies each review, checks the counts match, and keeps the
`reviews` table until a later release, after an emptiness check.

**B. Make reviews first-class.** Add a uuid, a `review` URI kind, an
`archived_at`, an arkiv record kind, `--merge` rules and MCP tools. This
duplicates most of the marginalia machinery for one more record kind.

Option A gives the guarantees with no new surfaces. Option B keeps a
separate review rating and a typed title, which matters only if a second
rating per book is wanted.

### Questions for Alex

- A or B?
- Under A, where should a review's own rating go when the book already
  has a different rating?

Before choosing, count what the live library holds, read-only:

```sql
SELECT count(*) FROM reviews;
SELECT count(*) FROM personal_metadata
 WHERE personal_tags IS NOT NULL AND personal_tags NOT IN ('[]', 'null');
```

If both are zero, the migration only has to stop new writes, and the
choice can rest on the design alone.
