"""FTS5 query-safety helper (memex contract C22).

User text is never handed to FTS5's ``MATCH`` as query syntax. By default it
is quoted as literals by the shared helper ``arkiv.kit.fts.fts_literal``:
split on whitespace, strip ASCII control characters, wrap each token in
double quotes (an embedded ``"`` doubled), and join with spaces, which FTS5
reads as an implicit AND. Operators (``AND``, ``OR``, ``NEAR``), prefix
wildcards (``*``), column filters (``title:``) and signs (``-``) are then
plain text, so ``C++``, ``O'Brien`` and ``self-help`` match what the
tokenizer indexed instead of raising a syntax error.

Raw FTS5 syntax is an explicit opt-in: ``raw=True`` on :func:`fts_query`
(the ``raw_fts`` argument of the MCP tools), ``advanced=True`` on the older
:func:`safe_fts_query`.
"""

from __future__ import annotations

from typing import Optional

from arkiv.kit.fts import fts_literal

__all__ = ["fts_query", "safe_fts_query"]


def fts_query(text: str, *, raw: bool = False, prefix: bool = False) -> Optional[str]:
    """The ``MATCH`` expression for *text*, or ``None`` when there is nothing
    to search for (the caller returns an empty result).

    Default: each token is a quoted literal and the literals are ANDed.
    ``prefix=True`` makes the last token a prefix match. ``raw=True`` passes
    the text through as FTS5 syntax (``None`` if blank).
    """
    return fts_literal(text, prefix, raw=raw)


def safe_fts_query(user_input: str, *, advanced: bool = False) -> str:
    """Convert a user-provided search string into a safe FTS5 MATCH query.

    Same quoting as :func:`fts_query`, but returns ``""`` (not ``None``) for
    input with no tokens, which existing callers test for. ``advanced=True``
    returns the input unchanged (raw FTS5 syntax, the caller's opt-in).

    Since contract v2 (2026-12) a double quote inside a token is kept and
    doubled inside the literal, where it used to split the token; the
    unicode61 tokenizer drops the quote either way, so the match is the
    same.
    """
    if not isinstance(user_input, str):
        raise TypeError(f"expected str, got {type(user_input).__name__}")
    if advanced:
        return user_input
    return fts_literal(user_input) or ""
