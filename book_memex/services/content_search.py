"""Per-segment content search (``book_content_fts``), shared by REST and MCP.

One SQL builder and one hit shape for every content-search surface: the MCP
tools ``search_book_content`` / ``search_library_content`` and (once it is
switched over) the REST ``/api/books/{id}/search`` and ``/api/search/content``
routes, which still carry a verbatim copy of this SQL in ``server.py``.

Soft delete: by default a hit must come from a live book, a live file and a
live segment. Before 2026-12 only the segment's ``archived_at`` was checked,
so text from soft-deleted books still surfaced in library-wide search (audit
2026-12-17, book-A-B9 / book-B-B6).

Snippets come from FTS5's ``snippet()`` once ``lib migrate`` has rebuilt
``book_content_fts`` as ``(content, title)`` (heavy step
``book_content_fts_columns``; audit book-A-B5, P4), so a hit no longer loads
its whole segment. On a library still on the migration-12 table (columns
``text, title, book_id, content_id``, which ``book_content`` does not have,
so FTS5 cannot read a row back) they are built in Python from the segment
text, as before. Both mark matches with ``<mark>`` and leave the text
unescaped.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

from ..core.uri import build_book_uri

#: Words of context ``snippet()`` returns around a match (FTS5 caps it at 64).
SNIPPET_TOKENS = 32

_SELECT = """
    SELECT
        bc.id,
        f.book_id,
        bk.unique_id AS book_unique_id,
        bc.segment_type,
        bc.segment_index,
        bc.title,
        bc.anchor,
        {text_column},
        bm25(book_content_fts) AS rank
    FROM book_content_fts
    JOIN book_content bc ON bc.id = book_content_fts.rowid
    JOIN files f ON f.id = bc.file_id
    JOIN books bk ON bk.id = f.book_id
    WHERE book_content_fts MATCH :q
"""

#: Visibility predicate for a content row: its segment, file and book are all
#: live. Use it in any query over ``book_content bc JOIN files f JOIN books bk``.
ACTIVE_CONTENT_SQL = (
    "bc.archived_at IS NULL AND f.archived_at IS NULL AND bk.archived_at IS NULL"
)


_NATIVE_SNIPPET = (
    "snippet(book_content_fts, 0, '<mark>', '</mark>', '...', "
    f"{SNIPPET_TOKENS}) AS native_snippet"
)
_PYTHON_SNIPPET = "bc.content AS text_content"

_FTS_CONTENT_COLUMN = re.compile(r"fts5\s*\(\s*content\s*,", re.IGNORECASE)


def fts_has_content_column(session: Session) -> bool:
    """True when ``book_content_fts`` is the rebuilt ``(content, title)``
    table whose rows FTS5 can read back (``snippet()``, ``'rebuild'``)."""
    row = session.execute(text(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='book_content_fts'"
    )).fetchone()
    return bool(row and row[0] and _FTS_CONTENT_COLUMN.search(row[0]))


def content_search_sql(
    *, by_book: bool, include_archived: bool = False, native_snippet: bool = False,
) -> str:
    """The content-search SQL. Parameters: ``:q``, ``:limit``, ``:offset``,
    and ``:book_id`` when ``by_book``. Ties in rank break on the segment id,
    so pages do not overlap. ``native_snippet`` selects FTS5's ``snippet()``
    instead of the segment text (only valid on the rebuilt table)."""
    clauses = []
    if not include_archived:
        clauses.append(ACTIVE_CONTENT_SQL)
    if by_book:
        clauses.append("f.book_id = :book_id")
    where = "".join(f"\n      AND {c}" for c in clauses)
    select = _SELECT.format(text_column=_NATIVE_SNIPPET if native_snippet else _PYTHON_SNIPPET)
    return f"{select}{where}\n    ORDER BY rank, bc.id\n    LIMIT :limit OFFSET :offset\n"


def content_fragment(anchor: Any, segment_type: str) -> str:
    """Build a URI fragment from an anchor dict and segment type."""
    if not isinstance(anchor, dict):
        return ""
    if segment_type == "chapter" and "cfi" in anchor:
        return anchor["cfi"]
    if segment_type == "page" and "page" in anchor:
        return f"page={anchor['page']}"
    if segment_type == "text" and "offset" in anchor:
        return f"offset={anchor['offset']},length={anchor.get('length', 0)}"
    return ""


_QUOTED = re.compile(r'"((?:[^"]|"")*)"')
_RAW_NOISE = re.compile(r"\b(?:AND|OR|NOT|NEAR)\b|[()*^:+]")


def snippet_terms(fts_query: str) -> List[str]:
    """The words of an FTS5 expression to highlight, lower-cased.

    Quoted literals are unquoted (a doubled quote inside one counts as a
    quote, then quotes at the ends are dropped); a raw expression loses its
    operators, parentheses, column prefixes and ``*``.
    """
    quoted = _QUOTED.findall(fts_query or "")
    if quoted:
        words = [q.replace('""', '"').strip('"') for q in quoted]
    else:
        words = _RAW_NOISE.sub(" ", fts_query or "").split()
    return [w.lower() for w in words if w]


def make_snippet(content_text: str, query_tokens: str, max_words: int = 32) -> str:
    """Keyword-in-context snippet: the window around the first query token,
    with matches wrapped in ``<mark>``. The content is not HTML-escaped."""
    if not content_text:
        return ""
    text_lower = content_text.lower()
    tokens = snippet_terms(query_tokens)
    if not tokens:
        return content_text[:200] + ("..." if len(content_text) > 200 else "")

    best_pos = len(content_text)
    for tok in tokens:
        pos = text_lower.find(tok)
        if 0 <= pos < best_pos:
            best_pos = pos

    if best_pos >= len(content_text):
        return content_text[:200] + ("..." if len(content_text) > 200 else "")

    words = content_text.split()
    char_count = 0
    start_word = 0
    for i, w in enumerate(words):
        if char_count + len(w) >= best_pos:
            start_word = max(0, i - max_words // 4)
            break
        char_count += len(w) + 1

    window = words[start_word:start_word + max_words]
    snippet = " ".join(window)
    if start_word > 0:
        snippet = "..." + snippet
    if start_word + max_words < len(words):
        snippet = snippet + "..."

    for tok in tokens:
        snippet = re.sub(
            re.escape(tok),
            lambda m: f"<mark>{m.group(0)}</mark>",
            snippet,
            flags=re.IGNORECASE,
        )
    return snippet


def search_content(
    session: Session,
    fts_query: str,
    *,
    book_id: Optional[int] = None,
    limit: int = 20,
    offset: int = 0,
    include_archived: bool = False,
) -> List[Dict[str, Any]]:
    """Run an already-sanitized FTS5 query (see ``core.fts.safe_fts_query``)
    over book segments and return ranked hits.

    Each hit: ``content_id, book_id, book_uri, uri`` (``book_uri#fragment``),
    ``segment_type, segment_index, title, anchor, fragment, snippet, rank``. Archived books, files and
    segments are excluded unless ``include_archived``.
    """
    native = fts_has_content_column(session)
    sql = content_search_sql(
        by_book=book_id is not None, include_archived=include_archived, native_snippet=native,
    )
    params: Dict[str, Any] = {"q": fts_query, "limit": limit, "offset": offset}
    if book_id is not None:
        params["book_id"] = book_id
    rows = session.execute(text(sql), params).fetchall()

    hits: List[Dict[str, Any]] = []
    for r in rows:
        anchor = r.anchor
        if isinstance(anchor, str):
            try:
                anchor = json.loads(anchor)
            except (TypeError, ValueError):
                anchor = {}
        book_uri = build_book_uri(r.book_unique_id)
        fragment = content_fragment(anchor, r.segment_type)
        hits.append({
            "content_id": r.id,
            "book_id": r.book_id,
            "book_uri": book_uri,
            "uri": f"{book_uri}#{fragment}" if fragment else book_uri,
            "segment_type": r.segment_type,
            "segment_index": r.segment_index,
            "title": r.title,
            "anchor": anchor,
            "fragment": fragment,
            "snippet": (r.native_snippet or "") if native
            else make_snippet(r.text_content or "", fts_query),
            "rank": float(r.rank),
        })
    return hits
