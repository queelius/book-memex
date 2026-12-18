"""Metadata and lifecycle filters must run before ranked search pagination."""

from datetime import datetime

import pytest
from sqlalchemy import text

from book_memex.db.models import Book
from book_memex.library_db import Library


@pytest.fixture
def library(tmp_path):
    lib = Library.open(tmp_path / "library")
    yield lib
    lib.close()


def _add_book(library, name, *, language="en", archived=False):
    book = Book(
        unique_id=name, title="common", language=language,
        archived_at=datetime(2024, 1, 1) if archived else None,
    )
    library.session.add(book)
    library.session.flush()
    library.session.execute(text(
        "INSERT INTO books_fts (book_id, title, description, extracted_text) "
        "VALUES (:id, 'common', '', '')"
    ), {"id": book.id})
    return book


def test_metadata_filter_before_fts_limit(library):
    for index in range(5):
        _add_book(library, f"excluded-{index}", language="fr")
    _add_book(library, "selected", language="en")
    library.session.commit()

    assert [b.unique_id for b in library.search("common language:en", limit=1)] == ["selected"]


def test_archived_books_do_not_consume_result_limit(library):
    for index in range(5):
        _add_book(library, f"archived-{index}", archived=True)
    _add_book(library, "visible")
    library.session.commit()

    assert [b.unique_id for b in library.search("common", limit=1)] == ["visible"]


def test_filtered_pages_reach_each_result_once(library):
    for index in range(6):
        _add_book(library, f"excluded-{index}", language="fr")
    for index in range(3):
        _add_book(library, f"selected-{index}", language="en")
    library.session.commit()

    pages = [library.search("common language:en", limit=1, offset=i) for i in range(4)]
    assert [[b.unique_id for b in page] for page in pages] == [
        ["selected-0"], ["selected-1"], ["selected-2"], []
    ]


def test_parser_failure_is_not_retried_as_raw_fts(library, monkeypatch):
    """book-A-B8: the old fallback retried the raw string as an FTS5 query,
    which failed the same way and turned every error into "no results"."""
    from book_memex import search_parser

    _add_book(library, "first")
    library.session.commit()

    def fail_to_parse(self, query):
        raise ValueError("parser failure")

    monkeypatch.setattr(search_parser.SearchQueryParser, "parse", fail_to_parse)
    with pytest.raises(ValueError, match="parser failure"):
        library.search("common")


def test_duplicate_fts_rows_do_not_repeat_or_skip_books(library):
    """An old library can hold two books_fts rows for one book (before
    `lib migrate` dedupes them); search groups them, so pages stay exact."""
    for name in ("a", "b", "c"):
        book = _add_book(library, name)
        library.session.execute(text(
            "INSERT INTO books_fts (book_id, title, description, extracted_text) "
            "VALUES (:id, 'common', '', '')"
        ), {"id": book.id})
    library.session.commit()

    pages = [library.search("common", limit=1, offset=i) for i in range(4)]
    assert sorted(b.unique_id for page in pages for b in page) == ["a", "b", "c"]
    assert pages[3] == []


def test_invalid_filter_does_not_become_unfiltered_listing(library):
    _add_book(library, "visible")
    library.session.commit()
    assert library.search("rating:invalid") == []


# --- query compilation (audit 2026-12-17, book-A-B8) -------------------------


@pytest.fixture
def catalog(library):
    from book_memex.db.models import PersonalMetadata, Subject
    from book_memex.services.text_extraction import reindex_book_metadata

    def add(uid, title, *, subject=None, favorite=False, description=""):
        book = Book(unique_id=uid, title=title, description=description)
        library.session.add(book)
        library.session.flush()
        if subject:
            sub = library.session.query(Subject).filter_by(name=subject).first()
            book.subjects.append(sub or Subject(name=subject))
        library.session.add(PersonalMetadata(book_id=book.id, favorite=favorite))
        library.session.flush()
        reindex_book_metadata(library.session, book.id)

    add("cpp", "C++ Primer")
    add("sh", "The self-help book")
    add("dt", "Don't panic")
    add("pi", "3.14 and more")
    add("c", "Deep Learning")
    add("d", "Learning Deep Structures")
    add("py", "Python tricks", subject="programming", favorite=True)
    add("java", "Java tricks", subject="programming", favorite=True, description="java")
    library.session.commit()
    return library


def _ids(lib, query):
    return sorted(b.unique_id for b in lib.search(query))


@pytest.mark.parametrize("query, expected", [
    ("C++", ["cpp"]),
    ("self-help", ["sh"]),
    ("don't", ["dt"]),
    ("3.14", ["pi"]),
    ('title:"deep learning"', ["c"]),           # the phrase is kept
    ("tag:programming favorite:true NOT java", ["py"]),  # README example
    ("tag:programming -java", ["py"]),
    ("-java", ["c", "cpp", "d", "dt", "pi", "py", "sh"]),  # negation only
    ("(python OR java) AND tricks", ["java", "py"]),
    ("python OR", ["py"]),                      # dangling operator dropped
    ("python &", ["py"]),                       # a term with no words is dropped
    ("10:30", []),                              # not a field: no error
])
def test_search_compiles_terms_as_text(catalog, query, expected):
    assert _ids(catalog, query) == expected


def test_unknown_field_is_an_error_when_strict(catalog):
    from book_memex.search_parser import SearchSyntaxError

    with pytest.raises(SearchSyntaxError, match="isbn"):
        catalog.search("isbn:123", strict=True)
    assert _ids(catalog, '"isbn:123"') == []   # quoted, it is text


@pytest.fixture
def colon_catalog(catalog):
    from book_memex.services.text_extraction import reindex_book_metadata

    for uid, title in [("re", "Re:Frame and other essays"),
                       ("url", "Notes on http://example.com links")]:
        book = Book(unique_id=uid, title=title)
        catalog.session.add(book)
        catalog.session.flush()
        reindex_book_metadata(catalog.session, book.id)
    catalog.session.commit()
    return catalog


@pytest.mark.parametrize("query, expected", [
    ("re:frame", ["re"]),
    ("http://example.com", ["url"]),
    ("isbn:123", []),                       # searched as text, nothing has it
    ("tricks -re:frame", ["java", "py"]),   # a negated unknown field excludes text
    ("re:frame title:essays", ["re"]),      # known fields still work beside it
])
def test_unknown_field_is_text_by_default(colon_catalog, query, expected):
    # Library.search is lenient by default: the web search box and OPDS
    # search pass user text through, and a pasted URL must not be an error
    # (review F1: these returned HTTP 500).
    assert _ids(colon_catalog, query) == expected


def test_lenient_search_never_drops_the_term(colon_catalog):
    # Lenient is not the pre-B8 fallback: the token is searched, not dropped,
    # so an unknown field never lists the whole library.
    assert _ids(colon_catalog, "nosuchfield:zzz") == []


def test_negated_exact_filter_excludes(catalog):
    from book_memex.db.models import Book as B

    catalog.session.query(B).filter(B.unique_id == "py").one().language = "fr"
    catalog.session.commit()
    assert _ids(catalog, "tricks -language:fr") == ["java"]
    assert _ids(catalog, "tricks language:fr") == ["py"]
