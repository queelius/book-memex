"""Book-memex URI builder and parser.

Public URI kinds:
    book-memex://book/<unique_id>
    book-memex://marginalia/<uuid>
    book-memex://reading/<uuid>

Fragments (positions inside a Book); the MCP ``get_record`` tool resolves
the first three to bounded segment text (``segment`` in its result):
    book-memex://book/<unique_id>#page=<n>                 (PDF page, 1-based)
    book-memex://book/<unique_id>#epubcfi(/6/<2n>[<idref>]!/...)
                                                           (EPUB position; resolves to its chapter)
    book-memex://book/<unique_id>#offset=<o>,length=<n>    (byte range in a TXT/MD file;
                                                            content search emits it)
    book-memex://book/<unique_id>#cfi-range=<start>/to/<end>   (echoed, not resolved)
    book-memex://book/<unique_id>#text-match=<encoded>         (echoed, not resolved)

The fragment is anything after the first ``#`` and is returned verbatim. Ids
are escaped as ``memex/docs/uri-scheme.md`` says (exactly ``%`` and ``#`` are
percent-encoded, through the shared ``arkiv.kit.uri`` codec); book ids
(``isbn_...``, md5 hex, uuid hex) never contain either, so their URIs are
unchanged. This module has no SQLAlchemy dependency so it can be used by
both archive internals and external consumers.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from arkiv.kit.uri import InvalidURIError as _KitInvalidURIError
from arkiv.kit.uri import build_uri as _kit_build_uri
from arkiv.kit.uri import parse_uri as _kit_parse_uri

SCHEME = "book-memex"
KINDS = frozenset({"book", "marginalia", "reading"})


class InvalidUriError(ValueError):
    """Raised when a URI string does not match the book-memex scheme."""


@dataclass(frozen=True)
class ParsedUri:
    scheme: str
    kind: str
    id: str
    fragment: Optional[str]


def build_book_uri(unique_id: str) -> str:
    return _build("book", unique_id)


def build_marginalia_uri(uuid: str) -> str:
    return _build("marginalia", uuid)


def build_reading_uri(uuid: str) -> str:
    return _build("reading", uuid)


def build_uri(kind: str, ident: str, fragment: Optional[str] = None) -> str:
    """The canonical URI of a record of *kind* (escaped id), plus *fragment*."""
    base = _build(kind, ident)
    return f"{base}#{fragment}" if fragment else base


def _build(kind: str, ident: str) -> str:
    if not ident:
        raise ValueError(f"cannot build {kind} URI from empty id")
    if kind not in KINDS:
        raise ValueError(f"unknown URI kind: {kind}")
    return _kit_build_uri(SCHEME, kind, ident)


def parse_uri(uri: str) -> ParsedUri:
    """Parse a book-memex URI into its components (the id decoded).

    Raises InvalidUriError on any structural problem, another archive's
    scheme, or an unknown kind. An empty fragment (a trailing ``#``) is no
    fragment.
    """
    if not isinstance(uri, str) or "://" not in uri:
        raise InvalidUriError(f"not a URI: {uri!r}")

    scheme, _, rest = uri.partition("://")
    if scheme != SCHEME:
        raise InvalidUriError(
            f"expected scheme {SCHEME!r}, got {scheme!r} in {uri!r}"
        )
    kind = rest.partition("/")[0]
    if kind not in KINDS:
        raise InvalidUriError(f"unknown kind {kind!r} in {uri!r}")

    try:
        parsed = _kit_parse_uri(uri)
    except _KitInvalidURIError as exc:
        raise InvalidUriError(f"{exc} in {uri!r}") from None
    return ParsedUri(
        scheme=parsed.archive,
        kind=parsed.kind,
        id=parsed.id,
        fragment=parsed.fragment,
    )


def build_book_fragment_uri(unique_id: str, fragment: str) -> str:
    """Build a book URI with a fragment denoting a position or range."""
    return build_uri("book", unique_id, fragment or None)
