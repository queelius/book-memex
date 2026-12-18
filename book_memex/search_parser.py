"""
Advanced search query parser for book-memex.

Supports field-specific searches, boolean logic, and comparison operators.

Examples:
    title:Python rating:>=4 format:pdf
    author:"Donald Knuth" series:TAOCP
    tag:programming favorite:true NOT java
    "machine learning" OR "deep learning"

Compilation (audit 2026-12-17, book-A-B8). Every text term reaches FTS5 as
a quoted string literal, so punctuation is data, not syntax (``C++``,
``self-help``, ``don't`` and ``3.14`` used to make the MATCH fail and the
search return nothing). A quoted phrase stays one phrase, also after a
field (``title:"deep learning"``). Adjacent terms are joined with an
explicit ``AND``; ``OR`` and balanced parentheses pass through. A negated
term (``NOT java``, ``-java``, ``-title:java``) never enters the MATCH
expression: it becomes an exclusion (``books.id NOT IN (...)``), so a
query of only negations and filters works. A ``field:`` that is not a
known field is never dropped. A strict parser (the default here, and
``Library.search(strict=True)``) reports it (``ParsedQuery.errors``;
:class:`SearchSyntaxError`); quote the term to search for it as text. A
lenient parser (``strict=False``, the default of ``Library.search``, which
the web search box and OPDS search use) searches the whole ``word:word``
token as text, so a pasted URL or ``re:frame`` is a plain search, not an
error.
"""

import re
from typing import List, Dict, Any, Optional, Tuple
from dataclasses import dataclass, field

from arkiv.kit.fts import quote_term


class SearchSyntaxError(ValueError):
    """A search query that cannot be compiled (an unknown field)."""


@dataclass
class SearchToken:
    """Represents a single search token."""
    type: str  # 'field', 'text', 'operator', 'phrase'
    value: str
    field: Optional[str] = None
    operator: Optional[str] = None  # For comparisons: '=', '>', '>=', '<', '<=', '-' (range)
    negated: bool = False
    raw: Optional[str] = None  # the field token as typed (``name:value``)


@dataclass
class ParsedQuery:
    """Parsed search query with structured tokens."""
    tokens: List[SearchToken] = field(default_factory=list)
    fts_query: Optional[str] = None  # Combined FTS query for title/description/text
    filters: Dict[str, Any] = field(default_factory=dict)  # Exact filters (language, format, etc.)
    # FTS5 expressions a result must NOT match (negated text and FTS fields).
    fts_exclude: List[str] = field(default_factory=list)
    # Exact-filter fields that were negated (-language:en, NOT format:pdf).
    negated_filters: set = field(default_factory=set)
    # Problems that make the query unusable (unknown fields).
    errors: List[str] = field(default_factory=list)

    def has_fts_terms(self) -> bool:
        """Check if query has full-text search terms."""
        return bool(self.fts_query)

    def has_exclusions(self) -> bool:
        """Check if query excludes full-text matches."""
        return bool(self.fts_exclude)

    def has_filters(self) -> bool:
        """Check if query has filter conditions."""
        return bool(self.filters)


class SearchQueryParser:
    """
    Parser for advanced search queries with field specifiers and boolean logic.

    Syntax:
        - Field searches: field:value (e.g., title:Python, author:Knuth)
        - Phrases: "quoted text" (e.g., "machine learning")
        - Boolean: AND (implicit), OR (explicit), NOT/-prefix (negation)
        - Comparisons: rating:>=4, rating:3-5
        - Multiple fields: title:python format:pdf (implicit AND)

    Field mappings:
        - title: Book title
        - author: Author names
        - tag/subject: Subjects/tags
        - description: Book description
        - series: Series name
        - publisher: Publisher name
        - language: Language code (exact match)
        - format: File format (exact match)
        - rating: Personal rating (numeric comparison)
        - favorite: Favorite status (boolean)
        - status: Reading status (exact match)
    """

    # Field aliases
    FIELD_ALIASES = {
        'tag': 'subject',
        'tags': 'subject',
        'subjects': 'subject',
        'lang': 'language',
        'fmt': 'format',
        'type': 'format',
    }

    # Fields that support FTS (full-text search)
    FTS_FIELDS = {'title', 'description', 'text', 'author', 'subject'}

    # Fields that are exact filters (not FTS)
    FILTER_FIELDS = {'language', 'format', 'series', 'publisher', 'rating', 'favorite', 'status'}

    # Numeric fields that support comparison operators
    NUMERIC_FIELDS = {'rating'}

    # Boolean fields
    BOOLEAN_FIELDS = {'favorite'}

    # books_fts column for each FTS field searched there.
    FTS_COLUMNS = {'title': 'title', 'description': 'description', 'text': 'extracted_text'}

    def __init__(self, strict: bool = True):
        # strict: an unknown ``field:`` is an error; otherwise the token is
        # searched as text (see the module doc).
        self.strict = strict
        # Regex patterns. A field name starts with a letter, so "10:30"
        # stays text.
        self.field_pattern = re.compile(r'([A-Za-z]\w*):(>=|<=|>|<|=)?("[^"]+"|[\S]+)')
        self.phrase_pattern = re.compile(r'"([^"]+)"')
        self.operator_pattern = re.compile(r'\b(AND|OR|NOT)\b', re.IGNORECASE)

    def parse(self, query: str) -> ParsedQuery:
        """
        Parse search query into structured format.

        Args:
            query: Search query string

        Returns:
            ParsedQuery with tokens, FTS query, and filters
        """
        if not query or not query.strip():
            return ParsedQuery()

        query = query.strip()
        tokens = []
        remaining_text = []
        pos = 0

        # Track OR groups for FTS
        or_groups = []
        current_or_group = []

        while pos < len(query):
            # Skip whitespace
            if query[pos].isspace():
                pos += 1
                continue

            # Check for NOT operator or -prefix
            negated = False
            if query[pos:pos+4].upper() == 'NOT ' or query[pos] == '-':
                negated = True
                if query[pos] == '-':
                    pos += 1
                else:
                    pos += 4
                while pos < len(query) and query[pos].isspace():
                    pos += 1

            # Grouping parentheses (passed to FTS5 when balanced)
            if query[pos] in '()':
                tokens.append(SearchToken(type='operator', value=query[pos]))
                pos += 1
                continue

            # Check for OR operator
            if query[pos:pos+3].upper() == 'OR ':
                tokens.append(SearchToken(type='operator', value='OR'))
                pos += 3
                continue

            # Check for AND operator (usually implicit, but can be explicit)
            if query[pos:pos+4].upper() == 'AND ':
                tokens.append(SearchToken(type='operator', value='AND'))
                pos += 4
                continue

            # Try to match field:value
            field_match = self.field_pattern.match(query, pos)
            if field_match:
                field_name = field_match.group(1).lower()
                operator = field_match.group(2) or '='
                value = field_match.group(3).strip('"')

                # Apply field aliases
                field_name = self.FIELD_ALIASES.get(field_name, field_name)

                tokens.append(SearchToken(
                    type='field',
                    field=field_name,
                    value=value,
                    operator=operator,
                    negated=negated,
                    raw=field_match.group(0),
                ))
                pos = field_match.end()
                continue

            # Try to match quoted phrase
            phrase_match = self.phrase_pattern.match(query, pos)
            if phrase_match:
                phrase = phrase_match.group(1)
                tokens.append(SearchToken(
                    type='phrase',
                    value=phrase,
                    negated=negated
                ))
                pos = phrase_match.end()
                continue

            # Match single word
            end_pos = pos
            while end_pos < len(query) and not query[end_pos].isspace():
                end_pos += 1

            if end_pos > pos:
                word = query[pos:end_pos]
                # Closing parentheses at the end of a word close a group. (A
                # word never starts with one: those are taken above.)
                closers = len(word) - len(word.rstrip(')'))
                if closers:
                    word = word[:-closers]
                if word.upper() in ('OR', 'AND'):
                    tokens.append(SearchToken(type='operator', value=word.upper()))
                elif word.upper() != 'NOT':  # a trailing NOT negates nothing
                    tokens.append(SearchToken(
                        type='text',
                        value=word,
                        negated=negated
                    ))
                tokens.extend(SearchToken(type='operator', value=')') for _ in range(closers))
                pos = end_pos
                continue

            pos += 1

        # Build ParsedQuery from tokens
        parsed = ParsedQuery(tokens=tokens)
        self._build_fts_and_filters(parsed)

        return parsed

    def _build_fts_and_filters(self, parsed: ParsedQuery):
        """
        Build the FTS expression, exclusions and filters from parsed tokens.

        Modifies parsed query in place (see the module doc for the rules).
        """
        items: List[str] = []  # FTS5 operands, 'OR', '(' and ')'
        filters: Dict[str, Any] = {}

        for token in parsed.tokens:
            if token.type == 'operator':
                if token.value in ('OR', '(', ')'):
                    items.append(token.value)
                continue  # AND is implicit

            if token.type == 'field':
                name = token.field
                value = token.value
                if name in ('subject', 'author'):
                    # Join tables, not FTS: EXISTS / NOT EXISTS conditions.
                    filters.setdefault(name + 's', []).append((value, token.negated))
                elif name in self.FTS_COLUMNS:
                    term = self._fts_term(value, self.FTS_COLUMNS[name])
                    if term is None:
                        continue
                    if token.negated:
                        parsed.fts_exclude.append(term)
                    else:
                        items.append(term)
                elif name in self.FILTER_FIELDS:
                    if name in self.NUMERIC_FIELDS:
                        filters[name] = self._parse_numeric_filter(value, token.operator)
                    elif name in self.BOOLEAN_FIELDS:
                        filters[name] = value.lower() in ('true', 'yes', '1')
                    else:
                        filters[name] = value
                    if token.negated:
                        parsed.negated_filters.add(name)
                    else:
                        parsed.negated_filters.discard(name)
                elif self.strict:
                    known = sorted(
                        self.FTS_FIELDS | self.FILTER_FIELDS | set(self.FIELD_ALIASES)
                    )
                    parsed.errors.append(
                        f"unknown search field {name!r} (known: {', '.join(known)}); "
                        f"to search for text with a colon, put it in quotes"
                    )
                else:
                    # Lenient: the whole token is text (a URL, ``re:frame``).
                    term = self._fts_term(token.raw or f"{name}:{value}")
                    if term is not None:
                        (parsed.fts_exclude if token.negated else items).append(term)
                continue

            # text and phrase
            term = self._fts_term(token.value)
            if term is None:
                continue
            if token.negated:
                parsed.fts_exclude.append(term)
            else:
                items.append(term)

        expression = self._join(items)
        parsed.fts_query = expression or None
        parsed.filters = filters

    @staticmethod
    def _fts_term(value: str, column: Optional[str] = None) -> Optional[str]:
        """*value* as an FTS5 string literal (one phrase), optionally limited
        to *column*; None when it holds no word characters (FTS5 would read
        an empty phrase, which makes an AND match nothing)."""
        if not any(ch.isalnum() for ch in value):
            return None
        literal = quote_term(value)
        return f"{column}:{literal}" if column else literal

    @staticmethod
    def _join(items: List[str]) -> str:
        """Join operands with explicit AND (FTS5 has no implicit AND next
        to a group), keeping OR and balanced parentheses and dropping the
        ones that would be syntax errors."""
        def tidy(seq: List[str]) -> List[str]:
            changed = True
            while changed:
                changed = False
                out: List[str] = []
                for i, item in enumerate(seq):
                    prev = out[-1] if out else None
                    nxt = seq[i + 1] if i + 1 < len(seq) else None
                    if item == 'OR' and (prev in (None, 'OR', '(') or nxt in (None, 'OR', ')')):
                        changed = True
                        continue
                    if item == ')' and prev == '(':
                        out.pop()
                        changed = True
                        continue
                    out.append(item)
                seq = out
            return seq

        seq = tidy(items)
        depth, balanced = 0, True
        for item in seq:
            depth += {'(': 1, ')': -1}.get(item, 0)
            if depth < 0:
                balanced = False
                break
        if not balanced or depth != 0:
            seq = tidy([i for i in seq if i not in ('(', ')')])

        parts: List[str] = []
        for item in seq:
            if parts and parts[-1] not in ('OR', '(') and item not in ('OR', ')'):
                parts.append('AND')
            parts.append(item)
        return ' '.join(parts)

    def _parse_numeric_filter(self, value: str, operator: str) -> Dict[str, Any]:
        """
        Parse numeric filter with comparison operator.

        Examples:
            rating:5 -> {'=': 5}
            rating:>=4 -> {'>=': 4}
            rating:3-5 -> {'>=': 3, '<=': 5}
        """
        # Check for range (e.g., 3-5)
        if '-' in value and operator == '=':
            parts = value.split('-')
            if len(parts) == 2:
                try:
                    min_val = float(parts[0].strip())
                    max_val = float(parts[1].strip())
                    return {'>=': min_val, '<=': max_val}
                except ValueError:
                    pass

        # Single value with operator
        try:
            num_val = float(value)
            return {operator: num_val}
        except ValueError:
            return {}

    def to_sql_conditions(self, parsed: ParsedQuery) -> Tuple[str, Dict[str, Any]]:
        """
        Convert parsed query to SQL WHERE conditions.

        Returns:
            Tuple of (where_clause, params_dict)

        This is used by Library.search() to build the final SQL query.
        """
        conditions = []
        params = {}

        # Handle filters
        for field, value in parsed.filters.items():
            first = len(conditions)
            if field == 'subjects':
                # Handle subject filtering (many-to-many)
                for i, (subject, negated) in enumerate(value):
                    param_name = f'subject_{i}'
                    if negated:
                        conditions.append(
                            f"NOT EXISTS (SELECT 1 FROM book_subjects bs "
                            f"JOIN subjects s ON bs.subject_id = s.id "
                            f"WHERE bs.book_id = books.id AND s.name LIKE :{param_name})"
                        )
                    else:
                        conditions.append(
                            f"EXISTS (SELECT 1 FROM book_subjects bs "
                            f"JOIN subjects s ON bs.subject_id = s.id "
                            f"WHERE bs.book_id = books.id AND s.name LIKE :{param_name})"
                        )
                    params[param_name] = f"%{subject}%"

            elif field == 'authors':
                # Handle author filtering (many-to-many)
                for i, (author, negated) in enumerate(value):
                    param_name = f'author_{i}'
                    if negated:
                        conditions.append(
                            f"NOT EXISTS (SELECT 1 FROM book_authors ba "
                            f"JOIN authors a ON ba.author_id = a.id "
                            f"WHERE ba.book_id = books.id AND a.name LIKE :{param_name})"
                        )
                    else:
                        conditions.append(
                            f"EXISTS (SELECT 1 FROM book_authors ba "
                            f"JOIN authors a ON ba.author_id = a.id "
                            f"WHERE ba.book_id = books.id AND a.name LIKE :{param_name})"
                        )
                    params[param_name] = f"%{author}%"

            elif field == 'rating':
                # Numeric comparison via personal_metadata. A value that is
                # not a number matches nothing (it used to drop the filter).
                if not value:
                    conditions.append("0")
                for op, val in value.items():
                    param_name = f'rating_{op.replace("<", "lt").replace(">", "gt").replace("=", "eq")}'
                    conditions.append(
                        f"EXISTS (SELECT 1 FROM personal_metadata pm "
                        f"WHERE pm.book_id = books.id AND pm.rating {op} :{param_name})"
                    )
                    params[param_name] = val

            elif field == 'favorite':
                # Boolean via personal_metadata
                conditions.append(
                    f"EXISTS (SELECT 1 FROM personal_metadata pm "
                    f"WHERE pm.book_id = books.id AND pm.favorite = :favorite)"
                )
                params['favorite'] = value

            elif field == 'status':
                # Reading status via personal_metadata
                conditions.append(
                    f"EXISTS (SELECT 1 FROM personal_metadata pm "
                    f"WHERE pm.book_id = books.id AND pm.reading_status = :status)"
                )
                params['status'] = value

            elif field == 'format':
                # File format
                conditions.append(
                    f"EXISTS (SELECT 1 FROM files f "
                    f"WHERE f.book_id = books.id AND LOWER(f.format) = :format)"
                )
                params['format'] = value.lower()

            elif field == 'language':
                conditions.append("books.language = :language")
                params['language'] = value

            elif field == 'series':
                conditions.append("books.series LIKE :series")
                params['series'] = f"%{value}%"

            elif field == 'publisher':
                conditions.append("books.publisher LIKE :publisher")
                params['publisher'] = f"%{value}%"

            if field in parsed.negated_filters and len(conditions) > first:
                # NULL (no language, no series) counts as "not equal".
                group = " AND ".join(conditions[first:])
                conditions[first:] = [f"NOT COALESCE(({group}), 0)"]

        # Negated text and FTS fields: one uncorrelated FTS lookup each.
        # (A correlated EXISTS would rerun the MATCH for every book; the
        # book_id filter skips ghost rows, whose NULL would empty NOT IN.)
        for i, expression in enumerate(parsed.fts_exclude):
            param_name = f'fts_not_{i}'
            conditions.append(
                f"books.id NOT IN (SELECT book_id FROM books_fts "
                f"WHERE books_fts MATCH :{param_name} AND book_id IS NOT NULL)"
            )
            params[param_name] = expression

        where_clause = ' AND '.join(conditions) if conditions else ''
        return where_clause, params


# Convenience function for parsing queries
def parse_search_query(query: str, *, strict: bool = True) -> ParsedQuery:
    """Parse a search query string."""
    parser = SearchQueryParser(strict=strict)
    return parser.parse(query)


def compile_search_query(
    query: str, *, strict: bool = True,
) -> Tuple[ParsedQuery, str, Dict[str, Any]]:
    """Parse *query* and compile its filters: ``(parsed, where, params)``.

    With ``strict`` (the default) raises :class:`SearchSyntaxError` when the
    query names an unknown field; otherwise that token is searched as text.
    """
    parser = SearchQueryParser(strict=strict)
    parsed = parser.parse(query)
    if parsed.errors:
        raise SearchSyntaxError("; ".join(parsed.errors))
    where, params = parser.to_sql_conditions(parsed)
    return parsed, where, params
