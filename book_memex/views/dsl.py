"""
Views DSL Evaluator.

Implements a composable DSL for selecting, transforming, and ordering books.
The DSL follows SICP principles: primitives, combination, abstraction, closure.

Grammar:
    view := {select?: selector, transform?: transform, order?: ordering}

    selector := 'all' | 'none'
              | {filter: predicate}
              | {ids: [int, ...]}
              | {view: string}
              | {union: [selector, ...]}
              | {intersect: [selector, ...]}
              | {difference: [selector, selector]}
              | {sql: "SELECT id FROM books WHERE ..."}

    predicate := {field: value}
               | {field: {op: value}}
               | {and: [predicate, ...]}
               | {or: [predicate, ...]}
               | {not: predicate}

    transform := 'identity'
               | {override: {book_id: {field: value, ...}, ...}}
               | {compose: [transform, ...]}

    ordering := {by: field}
              | {by: field, desc: bool}
              | {custom: [int, ...]}
              | {then: [ordering, ...]}

Evaluation compiles a definition to SQL (book-B-P2): the selector becomes one
boolean expression over ``books`` (set operations as ``OR`` / ``AND`` /
``AND NOT`` of never-NULL terms), the ordering becomes ``ORDER BY`` keys, and
``LIMIT``/``OFFSET`` and ``COUNT(*)`` run in SQLite. Only the books on the
requested page are loaded, with their relationships fetched in a few
``selectin`` queries. Transform overrides are folded into a per-book dict and
applied to the loaded page (and into ``CASE`` keys when they affect order).
Ties in any ordering are broken by book id, so results are deterministic.
"""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple, Union
from datetime import datetime, timezone
import json
import logging
from pathlib import Path

from sqlalchemy.orm import Session
from sqlalchemy import (
    and_, or_, not_, true, false, select, exists, func, case,
)

from ..eager import BOOK_LOAD_OPTIONS
from ..db.models import (
    Book, Author, Subject, Tag, File, PersonalMetadata, View,
    book_authors, book_subjects, book_tags,
)

logger = logging.getLogger(__name__)


@dataclass
class TransformedBook:
    """
    A book with optional view-specific overrides applied.

    The original book is preserved; overrides provide a view-specific lens.
    """
    book: Book
    title_override: Optional[str] = None
    description_override: Optional[str] = None
    position: Optional[int] = None

    @property
    def id(self) -> int:
        return self.book.id

    @property
    def title(self) -> str:
        return self.title_override if self.title_override else self.book.title

    @property
    def description(self) -> Optional[str]:
        return self.description_override if self.description_override else self.book.description

    @property
    def authors(self):
        return self.book.authors

    @property
    def subjects(self):
        return self.book.subjects

    @property
    def language(self):
        return self.book.language

    @property
    def files(self):
        return self.book.files

    @property
    def covers(self):
        return self.book.covers

    @property
    def personal(self):
        return self.book.personal

    def __repr__(self):
        override_marker = '*' if self.title_override or self.description_override else ''
        return f"<TransformedBook{override_marker}(id={self.id}, title='{self.title[:50]}')>"


class ViewEvaluator:
    """
    Evaluates view definitions against a library.

    ``evaluate(view) = order(transform(select(library)))``, compiled to SQL:
    see the module docstring. ``evaluate`` returns the whole ordered list;
    ``evaluate_page`` returns one page plus the total, which is what the REST
    API and the exporters need.
    """

    # Maximum depth for view references to prevent stack overflow
    MAX_VIEW_DEPTH = 20

    # Comparison operators: DSL key -> SQL operator method name.
    _COMPARISON_OPS = {
        'gte': '__ge__',
        'gt': '__gt__',
        'lte': '__le__',
        'lt': '__lt__',
        'eq': '__eq__',
        'ne': '__ne__',
    }

    # Row cap for the {sql: ...} selector, which must return every matching
    # id (the result is a set of books, not a page).
    SQL_SELECTOR_MAX_ROWS = 10_000_000
    # Wall-clock bound for the {sql: ...} selector where a caller asks for one:
    # the REST API passes this (contract C12 default). Local CLI commands and
    # exports run without a deadline, as before (review B-R6).
    SQL_SELECTOR_DEADLINE_S = 5.0

    # Eager loads for the books a caller receives (REST rows, exporters).
    EAGER_OPTIONS = BOOK_LOAD_OPTIONS

    def __init__(self, session: Session, *, sql_deadline_s: Optional[float] = None):
        """``sql_deadline_s`` bounds each ``{sql: ...}`` selector's wall-clock
        time; ``None`` (the default) runs it to completion."""
        self.session = session
        self.sql_deadline_s = sql_deadline_s
        self._view_cache: Dict[str, Optional[View]] = {}
        self._evaluating_views: Set[str] = set()  # Cycle detection

    # =========================================================================
    # Public API
    # =========================================================================

    def evaluate(
        self,
        definition: Dict[str, Any],
        view_name: Optional[str] = None
    ) -> List[TransformedBook]:
        """Evaluate a view definition and return every transformed book, in order."""
        books, _total = self.evaluate_page(definition, view_name=view_name)
        return books

    def evaluate_page(
        self,
        definition: Dict[str, Any],
        *,
        limit: Optional[int] = None,
        offset: int = 0,
        view_name: Optional[str] = None,
    ) -> Tuple[List[TransformedBook], int]:
        """One page of a view: ``(transformed books, total matching)``.

        ``limit=None`` returns everything from ``offset`` on.
        """
        compiled = self._compile(definition, view_name)
        total = self._count_compiled(compiled)
        return self._page_compiled(compiled, limit=limit, offset=offset), total

    def _compile(self, definition: Dict[str, Any], view_name: Optional[str]):
        """``(where, overrides, order)`` for a definition. A ``{sql: ...}``
        selector runs here, once, so count and page share its result."""
        context = view_name or '<anonymous>'
        where = self._where(definition, context)
        overrides = self._collect_overrides(definition.get('transform', 'identity'), context, 0)
        order = self._order_keys(definition.get('order', {'by': 'title'}), overrides, context)
        return where, overrides, order

    def _count_compiled(self, compiled) -> int:
        where, _overrides, _order = compiled
        return self.session.execute(
            select(func.count()).select_from(Book).where(where)
        ).scalar_one()

    def _page_compiled(
        self, compiled, *, limit: Optional[int], offset: int,
    ) -> List[TransformedBook]:
        where, overrides, order = compiled
        self._ensure_functions()
        stmt = select(Book).where(where).order_by(*order, Book.id).options(*self.EAGER_OPTIONS)
        if offset:
            stmt = stmt.offset(offset)
        if limit is not None:
            stmt = stmt.limit(limit)
        elif offset:
            stmt = stmt.limit(-1)
        books = self.session.execute(stmt).scalars().all()
        return [self._transformed(book, overrides) for book in books]

    def evaluate_ids(
        self,
        definition: Dict[str, Any],
        view_name: Optional[str] = None,
    ) -> List[int]:
        """The ordered book ids of a view, without loading any book."""
        context = view_name or '<anonymous>'
        where = self._where(definition, context)
        overrides = self._collect_overrides(definition.get('transform', 'identity'), context, 0)
        order = self._order_keys(definition.get('order', {'by': 'title'}), overrides, context)
        self._ensure_functions()
        rows = self.session.execute(select(Book.id).where(where).order_by(*order, Book.id))
        return [r[0] for r in rows]

    def evaluate_view(self, view_name: str) -> List[TransformedBook]:
        """Evaluate a named view from the database (refreshes its cached count)."""
        books, _total = self.evaluate_view_page(view_name)
        return books

    def evaluate_view_page(
        self, view_name: str, *, limit: Optional[int] = None, offset: int = 0,
    ) -> Tuple[List[TransformedBook], int]:
        """One page of a named view; refreshes the view's cached count."""
        view = self._get_view(view_name)
        if not view:
            raise ValueError(f"View '{view_name}' not found")

        compiled = self._compile(view.definition, view_name)
        total = self._count_compiled(compiled)
        # Store the count and commit *before* loading the page: a commit
        # expires every loaded object, and the eager-loaded books would then
        # reload one by one in the serializer (about 10 statements per row;
        # review B-R4).
        view.cached_count = total
        view.cached_at = datetime.now(timezone.utc)
        self.session.commit()
        return self._page_compiled(compiled, limit=limit, offset=offset), total

    def count(self, definition: Dict[str, Any]) -> int:
        """Count books matching a view definition (one ``COUNT(*)`` query)."""
        where = self._where(definition, '<count>')
        return self.session.execute(
            select(func.count()).select_from(Book).where(where)
        ).scalar_one()

    def _ensure_functions(self) -> None:
        """Register ``bm_casefold`` (used by ORDER BY keys) on this session's
        connection, and on every future connection of its engine."""
        _install_functions(self.session.get_bind())
        _register_sql_functions(self.session.connection().connection.driver_connection)

    # =========================================================================
    # Selector compilation
    # =========================================================================

    def _where(self, definition: Dict[str, Any], context: str):
        """WHERE clause for the books a definition selects (active books only).

        Soft-deleted (archived) books never appear in a view (workspace C1):
        views drive `--view` exports, `/api/views/*/books` and the HTML export
        sidebar (book-B-B6).
        """
        if not isinstance(definition, dict):
            raise ValueError(f"Invalid view definition in {context}: {definition!r}")
        selector = definition.get('select', 'all')
        return and_(Book.archived_at.is_(None), self._selector_clause(selector, context))

    def _selector_clause(self, selector: Union[str, Dict[str, Any]], context: str):
        """A boolean expression over ``books`` that is never NULL."""
        if selector == 'all':
            return true()
        if selector == 'none':
            return false()
        if not isinstance(selector, dict):
            raise ValueError(f"Invalid selector in {context}: {selector}")

        if 'filter' in selector:
            return self._predicate_clause(selector['filter'], context)

        if 'ids' in selector:
            ids = selector['ids']
            if not isinstance(ids, list):
                raise ValueError(f"'ids' must be a list in {context}")
            return self._id_in(ids)

        if 'id' in selector:
            return Book.id == selector['id']

        if 'view' in selector:
            return self._view_reference_clause(selector['view'], context)

        if 'union' in selector:
            selectors = selector['union']
            if not isinstance(selectors, list):
                raise ValueError(f"'union' must be a list in {context}")
            if not selectors:
                return false()
            return or_(*(self._selector_clause(sel, context) for sel in selectors))

        if 'intersect' in selector:
            selectors = selector['intersect']
            if not isinstance(selectors, list) or len(selectors) < 2:
                raise ValueError(f"'intersect' must be a list of 2+ selectors in {context}")
            return and_(*(self._selector_clause(sel, context) for sel in selectors))

        if 'difference' in selector:
            selectors = selector['difference']
            if not isinstance(selectors, list) or len(selectors) != 2:
                raise ValueError(f"'difference' must be a list of exactly 2 selectors in {context}")
            a = self._selector_clause(selectors[0], context)
            b = self._selector_clause(selectors[1], context)
            return and_(a, not_(b))

        if 'sql' in selector:
            return self._id_in(self._sql_selector_ids(selector['sql'], context))

        raise ValueError(f"Unknown selector type in {context}: {list(selector.keys())}")

    @staticmethod
    def _id_in(ids: List[Any]):
        """``books.id IN (...)`` for any number of ids, as one JSON parameter.

        A plain ``IN`` would bind one SQLite variable per id; ``json_each``
        keeps the statement the same size however many ids there are.
        """
        clean = []
        for value in ids:
            if isinstance(value, bool) or value is None:
                continue
            try:
                clean.append(int(value))
            except (TypeError, ValueError):
                continue
        if not clean:
            return false()
        rows = func.json_each(json.dumps(clean)).table_valued('value')
        return Book.id.in_(select(rows.c.value))

    def _view_reference_clause(self, view_name: str, context: str):
        """Selector of a named view, with cycle detection."""
        if view_name in self._evaluating_views:
            chain = context + f"→{view_name}"
            raise ValueError(f"Circular view reference detected: {chain}")

        if len(self._evaluating_views) >= self.MAX_VIEW_DEPTH:
            raise ValueError(
                f"View reference depth limit ({self.MAX_VIEW_DEPTH}) exceeded in {context}"
            )

        view = self._get_view(view_name)
        if not view:
            raise ValueError(f"Referenced view '{view_name}' not found in {context}")

        self._evaluating_views.add(view_name)
        try:
            selector = view.definition.get('select', 'all')
            return self._selector_clause(selector, f"{context}→{view_name}")
        finally:
            self._evaluating_views.discard(view_name)

    def _get_view(self, name: str) -> Optional[View]:
        """Get a view by name with caching."""
        if name not in self._view_cache:
            view = self.session.query(View).filter_by(name=name).first()
            self._view_cache[name] = view
        return self._view_cache[name]

    # -------------------------------------------------------------------------
    # {sql: ...} selector
    # -------------------------------------------------------------------------

    @staticmethod
    def _first_keyword(sql_query: str) -> str:
        """The first SQL keyword, after whitespace and ``--``/``/* */`` comments."""
        i, n = 0, len(sql_query)
        while i < n:
            if sql_query[i].isspace():
                i += 1
            elif sql_query.startswith('--', i):
                end = sql_query.find('\n', i + 2)
                i = n if end < 0 else end + 1
            elif sql_query.startswith('/*', i):
                end = sql_query.find('*/', i + 2)
                i = n if end < 0 else end + 2
            else:
                break
        j = i
        while j < n and (sql_query[j].isalnum() or sql_query[j] == '_'):
            j += 1
        return sql_query[i:j].upper()

    def _sql_selector_ids(self, sql_query: str, context: str) -> List[Any]:
        """Run a ``{sql: ...}`` selector and return the ids in its first column.

        The statement must be a ``SELECT`` or a ``WITH`` query (common table
        expressions, including ``RECURSIVE``). It runs through the shared
        bounded runner, :func:`arkiv.kit.sql.run_readonly`: a separate
        ``mode=ro`` connection built with ``Path.as_uri()`` (so ``#``, ``?``
        and ``%`` in the library path are safe), ``query_only``, an
        authorizer that admits only reads, one statement, and the
        evaluator's wall-clock deadline (``sql_deadline_s``; the REST API sets
        one, local commands do not).

        Examples:
            {sql: "SELECT id FROM books WHERE language = 'en'"}
            {sql: "WITH r AS (SELECT book_id FROM personal_metadata WHERE rating >= 4) SELECT book_id FROM r"}
        """
        from arkiv.kit.sql import ReadOnlyQueryError, run_readonly

        if not isinstance(sql_query, str) or self._first_keyword(sql_query) not in ('SELECT', 'WITH'):
            raise ValueError(f"SQL selector must be a SELECT query in {context}")

        db_path = Path(self.session.get_bind().url.database)
        try:
            result = run_readonly(
                db_path,
                sql_query,
                limit=self.SQL_SELECTOR_MAX_ROWS,
                default_limit=self.SQL_SELECTOR_MAX_ROWS,
                max_limit=self.SQL_SELECTOR_MAX_ROWS,
                max_bytes=None,
                deadline_s=self.sql_deadline_s,
            )
        except ReadOnlyQueryError as e:
            if e.code == 'multiple_statements':
                raise ValueError(f"SQL selector must be a single statement in {context}") from None
            if e.code == 'not_a_query':
                raise ValueError(f"SQL selector must be a SELECT query in {context}") from None
            raise ValueError(f"SQL error in {context}: {e}") from None

        if result.get('truncated'):
            raise ValueError(
                f"SQL selector in {context} stopped early ({result.get('reason')}); "
                "narrow the query"
            )
        if not result['columns']:
            return []
        first = result['columns'][0]
        return [row[first] for row in result['rows'] if row[first] is not None]

    # =========================================================================
    # Predicate compilation
    # =========================================================================

    def _predicate_clause(self, predicate: Dict[str, Any], context: str):
        """Compile a filter predicate to a never-NULL boolean expression."""
        if not isinstance(predicate, dict):
            raise ValueError(f"Invalid filter predicate in {context}: {predicate!r}")

        if 'and' in predicate:
            predicates = predicate['and']
            if not isinstance(predicates, list) or not predicates:
                raise ValueError(f"'and' must be a non-empty list in {context}")
            return and_(*(self._predicate_clause(p, context) for p in predicates))

        if 'or' in predicate:
            predicates = predicate['or']
            if not isinstance(predicates, list):
                raise ValueError(f"'or' must be a list in {context}")
            if not predicates:
                return false()
            return or_(*(self._predicate_clause(p, context) for p in predicates))

        if 'not' in predicate:
            return not_(self._predicate_clause(predicate['not'], context))

        terms = [
            self._field_clause(field, value, context)
            for field, value in predicate.items()
        ]
        return and_(true(), *terms)

    @staticmethod
    def _nonnull(column, condition):
        """``column IS NOT NULL AND condition``: never NULL, so ``NOT`` and
        set difference keep their set meaning for books with an empty field."""
        return and_(column.isnot(None), condition)

    @staticmethod
    def _personal(condition):
        """EXISTS a personal_metadata row for the book matching ``condition``."""
        return exists().where(PersonalMetadata.book_id == Book.id, condition)

    def _field_clause(self, field: str, value: Any, context: str):
        """One ``field: value`` predicate (or ``field: {op: value}``)."""
        if isinstance(value, dict):
            return self._comparison_clause(field, value, context)

        if field == 'subject':
            return exists().where(
                book_subjects.c.book_id == Book.id,
                book_subjects.c.subject_id == Subject.id,
                Subject.name.ilike(f"%{value}%"),
            )
        if field == 'author':
            return exists().where(
                book_authors.c.book_id == Book.id,
                book_authors.c.author_id == Author.id,
                Author.name.ilike(f"%{value}%"),
            )
        if field == 'tag':
            return exists().where(
                book_tags.c.book_id == Book.id,
                book_tags.c.tag_id == Tag.id,
                Tag.path.ilike(f"%{value}%"),
            )
        if field == 'format':
            return exists().where(File.book_id == Book.id, File.format.ilike(f"%{value}%"))
        if field == 'language':
            return self._nonnull(Book.language, Book.language == value)
        if field == 'title':
            return self._nonnull(Book.title, Book.title.ilike(f"%{value}%"))
        if field == 'publisher':
            return self._nonnull(Book.publisher, Book.publisher.ilike(f"%{value}%"))
        if field == 'series':
            return self._nonnull(Book.series, Book.series.ilike(f"%{value}%"))
        if field == 'favorite':
            liked = self._personal(PersonalMetadata.favorite == True)  # noqa: E712
            return liked if value else not_(liked)
        if field in ('reading_status', 'status'):
            return self._personal(PersonalMetadata.reading_status == value)
        if field == 'rating':
            return self._personal(PersonalMetadata.rating == value)
        if field == 'year':
            return self._nonnull(
                Book.publication_date, Book.publication_date.like(f"{value}%")
            )

        logger.warning(f"Unknown filter field '{field}' in {context}")
        return true()

    def _comparison_clause(self, field: str, comparison: Dict[str, Any], context: str):
        """``field: {op: value}``. Unsupported field/operator pairs match all books
        (as before); an unknown operator is an error."""
        if 'contains' in comparison:
            return self._field_clause(field, comparison['contains'], context)

        if 'in' in comparison:
            vals = comparison['in']
            if field == 'language':
                if not vals:
                    return false()
                return self._nonnull(Book.language, Book.language.in_(list(vals)))
            if field == 'id':
                return self._id_in(list(vals))
            return true()

        if 'between' in comparison:
            low, high = comparison['between']
            if field == 'rating':
                return self._personal(and_(
                    PersonalMetadata.rating >= low, PersonalMetadata.rating <= high,
                ))
            if field == 'year':
                return self._nonnull(Book.publication_date, and_(
                    Book.publication_date >= str(low), Book.publication_date <= str(high),
                ))
            return true()

        op_key = next((k for k in self._COMPARISON_OPS if k in comparison), None)
        if op_key is None:
            raise ValueError(f"Unknown comparison operator in {context}: {comparison}")
        op = self._COMPARISON_OPS[op_key]
        val = comparison[op_key]

        if field == 'rating':
            return self._personal(getattr(PersonalMetadata.rating, op)(val))
        if field == 'year':
            return self._nonnull(
                Book.publication_date, getattr(Book.publication_date, op)(str(val))
            )
        if field == 'pages':
            return self._nonnull(Book.page_count, getattr(Book.page_count, op)(val))
        return true()

    # =========================================================================
    # Transforms
    # =========================================================================

    def _collect_overrides(
        self, transform: Union[str, Dict[str, Any]], context: str, depth: int,
    ) -> Dict[int, Dict[str, Any]]:
        """Fold a transform into ``{book_id: {field: value}}``.

        Same precedence as the original interpreter: a dict's own
        ``override`` first, then its ``compose`` chain in order (later wins);
        a ``view`` reference is followed only when there is no ``compose``.
        """
        overrides: Dict[int, Dict[str, Any]] = {}
        self._fold_transform(transform, overrides, context, depth)
        return overrides

    def _fold_transform(self, transform, overrides, context: str, depth: int) -> None:
        if transform == 'identity':
            return
        if not isinstance(transform, dict):
            raise ValueError(f"Invalid transform in {context}: {transform}")
        if depth > self.MAX_VIEW_DEPTH:
            raise ValueError(
                f"Transform depth limit ({self.MAX_VIEW_DEPTH}) exceeded in {context}"
            )

        if 'override' in transform:
            for book_id_key, fields in (transform['override'] or {}).items():
                try:
                    book_id = int(book_id_key)
                except (TypeError, ValueError):
                    continue
                entry = overrides.setdefault(book_id, {})
                for key in ('title', 'description', 'position'):
                    if isinstance(fields, dict) and key in fields:
                        entry[key] = fields[key]

        if 'compose' in transform:
            for t in transform['compose']:
                self._fold_transform(t, overrides, context, depth + 1)
            return

        if 'view' in transform:
            view_name = transform['view']
            view = self._get_view(view_name)
            if view and 'transform' in view.definition:
                self._fold_transform(
                    view.definition['transform'], overrides,
                    f"{context}→{view_name}", depth + 1,
                )

    def _evaluate_transform(
        self,
        transform: Union[str, Dict[str, Any]],
        books: Union[Set[Book], List[TransformedBook]],
        context: str,
    ) -> List[TransformedBook]:
        """Apply a transform to already-selected books (in-memory form).

        Kept for callers that hold book objects; evaluation itself folds the
        transform with :meth:`_collect_overrides`. Existing overrides on
        ``TransformedBook`` inputs are preserved unless the transform sets
        the same field.
        """
        overrides = self._collect_overrides(transform, context, 0)
        out: List[TransformedBook] = []
        for item in books:
            tb = item if isinstance(item, TransformedBook) else TransformedBook(book=item)
            entry = overrides.get(tb.book.id)
            if entry:
                if 'title' in entry:
                    tb.title_override = entry['title']
                if 'description' in entry:
                    tb.description_override = entry['description']
                if 'position' in entry:
                    tb.position = entry['position']
            out.append(tb)
        return out

    @staticmethod
    def _transformed(book: Book, overrides: Dict[int, Dict[str, Any]]) -> TransformedBook:
        tb = TransformedBook(book=book)
        entry = overrides.get(book.id)
        if entry:
            tb.title_override = entry.get('title')
            tb.description_override = entry.get('description')
            tb.position = entry.get('position')
        return tb

    # =========================================================================
    # Ordering
    # =========================================================================

    def _order_keys(self, ordering, overrides: Dict[int, Dict[str, Any]], context: str) -> list:
        """ORDER BY expressions for an ordering (most significant first)."""
        if isinstance(ordering, str):
            ordering = {'by': ordering}
        if not isinstance(ordering, dict):
            raise ValueError(f"Invalid ordering in {context}: {ordering}")

        if 'custom' in ordering:
            custom = ordering['custom'] or []
            whens = {}
            for index, book_id in enumerate(custom):
                if isinstance(book_id, int) and not isinstance(book_id, bool) and book_id not in whens:
                    whens[book_id] = index
            if not whens:
                return []
            return [case(whens, value=Book.id, else_=len(custom))]

        if 'then' in ordering:
            keys: list = []
            for spec in ordering['then']:
                keys.extend(self._order_keys(spec, overrides, context))
            return keys

        field = ordering.get('by', 'title')
        desc = bool(ordering.get('desc', False))

        if field == 'position':
            positions = {
                book_id: entry['position'] for book_id, entry in overrides.items()
                if entry.get('position') is not None
            }
            if not positions:
                return []
            pos = case(positions, value=Book.id, else_=None)
            # Books without a position sort after the others (before them
            # when descending), as the old float('inf') key did.
            missing = pos.is_(None)
            return [missing.desc(), pos.desc()] if desc else [missing, pos]

        key = self._sort_key(field, overrides)
        return [key.desc() if desc else key]

    def _sort_key(self, field: str, overrides: Dict[int, Dict[str, Any]]):
        if field == 'author':
            first_author = (
                select(Author.name)
                .join(book_authors, book_authors.c.author_id == Author.id)
                .where(book_authors.c.book_id == Book.id)
                .order_by(book_authors.c.position, Author.id)
                .limit(1)
                .scalar_subquery()
            )
            return func.bm_casefold(func.coalesce(first_author, ''))
        if field in ('date', 'publication_date'):
            return func.coalesce(Book.publication_date, '')
        if field == 'rating':
            rating = (
                select(PersonalMetadata.rating)
                .where(PersonalMetadata.book_id == Book.id)
                .limit(1)
                .scalar_subquery()
            )
            return func.coalesce(rating, 0)
        if field == 'created_at':
            return Book.created_at
        if field == 'id':
            return Book.id
        # 'title' and any unknown field: the title, view overrides first.
        titles = {
            book_id: entry['title'] for book_id, entry in overrides.items()
            if entry.get('title')
        }
        title = Book.title
        if titles:
            title = case(titles, value=Book.id, else_=Book.title)
        return func.bm_casefold(func.coalesce(title, ''))


def _casefold(value):
    """Python ``str.lower`` for ORDER BY (SQLite's ``lower`` is ASCII-only)."""
    return value.lower() if isinstance(value, str) else value


def _register_sql_functions(dbapi_connection) -> None:
    try:
        dbapi_connection.create_function('bm_casefold', 1, _casefold, deterministic=True)
    except (TypeError, NotImplementedError):  # pragma: no cover - very old sqlite
        dbapi_connection.create_function('bm_casefold', 1, _casefold)


def _install_functions(engine) -> None:
    """Make ``bm_casefold`` available on every connection of ``engine``."""
    from sqlalchemy import event

    if getattr(engine, '_book_memex_view_functions', False):
        return
    event.listen(engine, 'connect', lambda conn, _rec: _register_sql_functions(conn))
    engine._book_memex_view_functions = True


# ============================================================================
# Built-in Virtual Views
# ============================================================================

BUILTIN_VIEWS = {
    'all': {
        'description': 'All books in the library',
        'select': 'all',
        'order': {'by': 'title'}
    },
    'favorites': {
        'description': 'Books marked as favorites',
        'select': {'filter': {'favorite': True}},
        'order': {'by': 'title'}
    },
    'reading': {
        'description': 'Books currently being read',
        'select': {'filter': {'reading_status': 'reading'}},
        'order': {'by': 'title'}
    },
    'completed': {
        'description': 'Books that have been read',
        'select': {'filter': {'reading_status': 'read'}},
        'order': {'by': 'title'}
    },
    'unread': {
        'description': 'Books not yet started',
        'select': {'filter': {'reading_status': 'unread'}},
        'order': {'by': 'title'}
    },
    'recent': {
        'description': 'Recently added books',
        'select': 'all',
        'order': {'by': 'created_at', 'desc': True}
    },
    'top-rated': {
        'description': 'Highest rated books',
        'select': {'filter': {'rating': {'gte': 4}}},
        'order': {'by': 'rating', 'desc': True}
    }
}


def get_builtin_view(name: str) -> Optional[Dict[str, Any]]:
    """Get a built-in virtual view definition."""
    return BUILTIN_VIEWS.get(name)


def is_builtin_view(name: str) -> bool:
    """Check if a view name is a built-in."""
    return name in BUILTIN_VIEWS
