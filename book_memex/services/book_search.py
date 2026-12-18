"""Metadata search over books for the MCP ``search_books`` tool.

Plain text is matched literally (memex contract C22): each whitespace
token must occur in the book's title, subtitle, series, author names,
subject names or description (a case-insensitive substring match), or in
its ``books_fts`` row (title, description and extracted text, porter
stemmed, the token quoted as an FTS5 literal). So ``C++``, ``O'Brien`` and
``self-help`` find what they say, and a book with no ``books_fts`` row
(audit book-A-B11) is still found by its title and authors. Books with every
token in the title rank first, then by FTS5 rank, then by title.

``raw_fts=True`` is the explicit opt-in for FTS5 syntax over ``books_fts``
(``NEAR``, ``OR``, column filters ``title:...``); a syntax error is an
error, not an empty result.

Typed filters (author, subject, language, format, reading status,
favorite) combine with AND. No text and no filters lists every book by
title, so the tool also pages through the library.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, selectinload

from arkiv.kit.fts import fts_terms, quote_term

from ..db.models import Book

READING_STATUSES = ("unread", "reading", "read", "abandoned")


def _like(value: str) -> str:
    """A LIKE pattern matching *value* as a literal substring (ESCAPE '\\')."""
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


@dataclass
class BookFilters:
    author: Optional[str] = None
    subject: Optional[str] = None
    language: Optional[str] = None
    format: Optional[str] = None
    reading_status: Optional[str] = None
    favorite: Optional[bool] = None


def _token_clause(i: int) -> str:
    p = f":t{i}"
    return (
        "("
        f"b.title LIKE {p} ESCAPE '\\' OR b.subtitle LIKE {p} ESCAPE '\\' "
        f"OR b.series LIKE {p} ESCAPE '\\' OR b.description LIKE {p} ESCAPE '\\' "
        "OR EXISTS (SELECT 1 FROM book_authors ba JOIN authors a ON a.id = ba.author_id "
        f"WHERE ba.book_id = b.id AND a.name LIKE {p} ESCAPE '\\') "
        "OR EXISTS (SELECT 1 FROM book_subjects bs JOIN subjects s ON s.id = bs.subject_id "
        f"WHERE bs.book_id = b.id AND s.name LIKE {p} ESCAPE '\\') "
        f"OR b.id IN (SELECT book_id FROM books_fts WHERE books_fts MATCH :q{i})"
        ")"
    )


def search_books(
    session: Session,
    query: Optional[str] = None,
    *,
    filters: Optional[BookFilters] = None,
    raw_fts: bool = False,
    include_archived: bool = False,
    limit: int = 20,
    offset: int = 0,
) -> List[Book]:
    """Books matching *query* and *filters*, at most ``limit + 1`` of them
    (the caller uses the extra row to report ``has_more``).

    Raises ValueError for an invalid ``reading_status`` or, with
    ``raw_fts``, an FTS5 syntax error.
    """
    f = filters or BookFilters()
    where: List[str] = []
    params: Dict[str, Any] = {}
    order: List[str] = []
    joins = ""

    if not include_archived:
        where.append("b.archived_at IS NULL")

    tokens: List[str] = []
    if query is not None and query.strip():
        if raw_fts:
            joins = (" JOIN (SELECT book_id, min(rank) AS fts_rank FROM books_fts "
                     "WHERE books_fts MATCH :raw GROUP BY book_id) r ON r.book_id = b.id")
            params["raw"] = query
            order.append("r.fts_rank")
        else:
            tokens = fts_terms(query)

    for i, token in enumerate(tokens):
        where.append(_token_clause(i))
        params[f"t{i}"] = _like(token)
        params[f"q{i}"] = quote_term(token)
    if tokens:
        title_all = " AND ".join(f"b.title LIKE :t{i} ESCAPE '\\'" for i in range(len(tokens)))
        joins += (" LEFT JOIN (SELECT book_id, min(rank) AS fts_rank FROM books_fts "
                  "WHERE books_fts MATCH :qall GROUP BY book_id) r ON r.book_id = b.id")
        params["qall"] = " ".join(quote_term(t) for t in tokens)
        order.append(f"CASE WHEN {title_all} THEN 0 ELSE 1 END")
        order.append("r.fts_rank IS NULL")
        order.append("r.fts_rank")

    if f.author:
        where.append("EXISTS (SELECT 1 FROM book_authors ba JOIN authors a ON a.id = ba.author_id "
                     "WHERE ba.book_id = b.id AND a.name LIKE :author ESCAPE '\\')")
        params["author"] = _like(f.author)
    if f.subject:
        where.append("(EXISTS (SELECT 1 FROM book_subjects bs JOIN subjects s ON s.id = bs.subject_id "
                     "WHERE bs.book_id = b.id AND s.name LIKE :subject ESCAPE '\\') "
                     "OR EXISTS (SELECT 1 FROM book_tags bt JOIN tags t ON t.id = bt.tag_id "
                     "WHERE bt.book_id = b.id AND t.path LIKE :subject ESCAPE '\\'))")
        params["subject"] = _like(f.subject)
    if f.language:
        where.append("lower(b.language) = lower(:language)")
        params["language"] = f.language
    if f.format:
        where.append("EXISTS (SELECT 1 FROM files fl WHERE fl.book_id = b.id "
                     "AND lower(fl.format) = lower(:format) AND fl.archived_at IS NULL)")
        params["format"] = f.format.lstrip(".")
    if f.reading_status:
        if f.reading_status not in READING_STATUSES:
            raise ValueError(
                f"reading_status must be one of {', '.join(READING_STATUSES)}, "
                f"got {f.reading_status!r}"
            )
        if f.reading_status == "unread":
            where.append("NOT EXISTS (SELECT 1 FROM personal_metadata pm WHERE pm.book_id = b.id "
                         "AND pm.reading_status IS NOT NULL AND pm.reading_status != 'unread')")
        else:
            where.append("EXISTS (SELECT 1 FROM personal_metadata pm WHERE pm.book_id = b.id "
                         "AND pm.reading_status = :status)")
            params["status"] = f.reading_status
    if f.favorite is not None:
        if f.favorite:
            where.append("EXISTS (SELECT 1 FROM personal_metadata pm WHERE pm.book_id = b.id "
                         "AND pm.favorite = 1)")
        else:
            where.append("NOT EXISTS (SELECT 1 FROM personal_metadata pm WHERE pm.book_id = b.id "
                         "AND pm.favorite = 1)")

    order.extend(["coalesce(b.sort_title, b.title) COLLATE NOCASE", "b.id"])
    sql = (
        f"SELECT b.id FROM books b{joins}"
        + (f" WHERE {' AND '.join(where)}" if where else "")
        + f" ORDER BY {', '.join(order)} LIMIT :limit OFFSET :offset"
    )
    params["limit"] = limit + 1
    params["offset"] = offset
    try:
        ids = [row[0] for row in session.execute(text(sql), params)]
    except OperationalError as exc:
        if raw_fts:  # the caller's FTS5 syntax: report it as their error
            raise ValueError(f"invalid FTS5 query: {exc.orig}") from None
        raise
    if not ids:
        return []
    # Files and personal metadata feed every result summary (formats,
    # status, rating): load them in one query each, not one per book
    # (audit P8). Authors, subjects and tags are selectin on the model.
    books = {
        b.id: b
        for b in session.query(Book)
        .options(selectinload(Book.files), selectinload(Book.personal))
        .filter(Book.id.in_(ids))
        .all()
    }
    return [books[i] for i in ids if i in books]
