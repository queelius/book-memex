"""Imports that fetch from the network: ebook URLs, OPDS entries, ISBN lookups.

Shared by the CLI (`import url|opds|isbn`) and the REST API so the two cannot
drift apart again (audit book-B-B25, B27, B28, M1):

* Downloads stream into a private temporary directory under their original
  file name (so the file-name title fallback sees a real name, not
  ``tmpab12cd``), stop at a size cap, and are always cleaned up.
* An ISBN lookup reuses an existing book when an ``isbn`` identifier row or
  the canonical ``isbn_<n>`` id already exists, and otherwise creates the book
  with the canonical id from :func:`book_memex.ident.compute_unique_id` and a
  ``books_fts`` row. Existing ids, including older ``md5("isbn:...")`` ids
  minted by the REST endpoint, are never rewritten.
* A remote OPDS feed is read with a size cap and parsed only after a
  streaming pre-pass refuses any DTD, so no entity can be declared, expanded
  or fetched (Wave 2 book-B followup).
"""

from __future__ import annotations

import contextlib
import re
import tempfile
import xml.etree.ElementTree as ET
from xml.parsers import expat
from pathlib import Path
from typing import Any, Dict, Iterator, Mapping, Optional, Tuple
from urllib.parse import unquote, urlparse

SUPPORTED_EXTENSIONS = frozenset({".pdf", ".epub", ".mobi", ".azw", ".azw3", ".txt"})

#: Largest download accepted for one ebook (1 GiB).
MAX_DOWNLOAD_BYTES = 1 << 30

#: Largest OPDS feed document accepted (16 MiB; one page is usually < 1 MiB).
MAX_FEED_BYTES = 16 << 20

_CONTENT_TYPE_EXT = (("epub", ".epub"), ("pdf", ".pdf"), ("mobi", ".mobi"))
_FILENAME_RE = re.compile(r"filename\*?=(?:UTF-8'')?[\"']?([^\"';]+)", re.IGNORECASE)


class RemoteImportError(ValueError):
    """A download or lookup that cannot become a book (bad type, too large...)."""


# --------------------------------------------------------------------------
# File names
# --------------------------------------------------------------------------


def safe_filename(name: Optional[str], default: str = "downloaded_book") -> str:
    """Reduce an untrusted name to one path component without control chars."""
    name = unquote(name or "")
    name = name.replace("\\", "/").split("/")[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip().strip(".")
    if not name:
        return default
    if len(name) > 200:
        stem, dot, ext = name.rpartition(".")
        name = (stem[: 200 - len(ext) - 1] + "." + ext) if dot and len(ext) <= 10 else name[:200]
    return name


def ext_from_content_type(content_type: str) -> Optional[str]:
    content_type = (content_type or "").lower()
    for marker, ext in _CONTENT_TYPE_EXT:
        if marker in content_type:
            return ext
    return None


def pick_filename(url: str, headers: Mapping[str, str], default_ext: Optional[str] = None) -> str:
    """Choose the local file name for a download.

    Content-Disposition first, then the URL path. The extension must be a
    supported ebook type; otherwise it comes from the Content-Type, then from
    ``default_ext``. Raises :class:`RemoteImportError` if none applies.
    """
    name = None
    match = _FILENAME_RE.search(headers.get("content-disposition", "") or "")
    if match:
        name = match.group(1)
    if not name:
        name = urlparse(url).path.rsplit("/", 1)[-1]
    name = safe_filename(name)

    ext = Path(name).suffix.lower()
    if ext in SUPPORTED_EXTENSIONS:
        return name
    ext = ext_from_content_type(headers.get("content-type", "")) or default_ext
    if not ext:
        raise RemoteImportError(
            "Unsupported file type. Supported: " + ", ".join(sorted(SUPPORTED_EXTENSIONS))
        )
    stem = Path(name).stem if Path(name).suffix else name
    return f"{stem or 'downloaded_book'}{ext}"


# --------------------------------------------------------------------------
# Downloads
# --------------------------------------------------------------------------


def _too_large(max_bytes: int) -> RemoteImportError:
    return RemoteImportError(f"Download exceeds the {max_bytes // (1 << 20)} MiB limit")


def download(url: str, dest_dir: Path, *, client, max_bytes: Optional[int] = None,
             default_ext: Optional[str] = None) -> Path:
    """Stream ``url`` into ``dest_dir`` with a size cap (sync httpx client).

    ``max_bytes`` defaults to :data:`MAX_DOWNLOAD_BYTES`.
    """
    max_bytes = MAX_DOWNLOAD_BYTES if max_bytes is None else max_bytes
    with client.stream("GET", url) as response:
        response.raise_for_status()
        declared = response.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > max_bytes:
            raise _too_large(max_bytes)
        dest = Path(dest_dir) / pick_filename(url, response.headers, default_ext)
        size = 0
        with open(dest, "wb") as fh:
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > max_bytes:
                    raise _too_large(max_bytes)
                fh.write(chunk)
    return dest


async def adownload(url: str, dest_dir: Path, *, client, max_bytes: Optional[int] = None,
                    default_ext: Optional[str] = None) -> Path:
    """Async twin of :func:`download` for ``httpx.AsyncClient``."""
    max_bytes = MAX_DOWNLOAD_BYTES if max_bytes is None else max_bytes
    async with client.stream("GET", url) as response:
        response.raise_for_status()
        declared = response.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > max_bytes:
            raise _too_large(max_bytes)
        dest = Path(dest_dir) / pick_filename(url, response.headers, default_ext)
        size = 0
        with open(dest, "wb") as fh:
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > max_bytes:
                    raise _too_large(max_bytes)
                fh.write(chunk)
    return dest


@contextlib.contextmanager
def download_dir() -> Iterator[Path]:
    """A private temporary directory removed on exit, success or not."""
    with tempfile.TemporaryDirectory(prefix="book-memex-import-") as tmp:
        yield Path(tmp)


def import_local_file(lib, path: Path, *, extract_text: bool = True, extract_cover: bool = True,
                      extractor=None):
    """Extract metadata from a downloaded or uploaded file and add it.

    ``extractor`` defaults to :func:`book_memex.extract_metadata.extract_metadata`.
    """
    if extractor is None:
        from .extract_metadata import extract_metadata as extractor

    metadata = extractor(str(path))
    return lib.add_book(path, metadata=metadata, extract_text=extract_text,
                        extract_cover=extract_cover)


# --------------------------------------------------------------------------
# OPDS feeds
# --------------------------------------------------------------------------


class UnsafeFeedError(ET.ParseError):
    """A remote feed refused before parsing: it declares a DTD, or is too large.

    A subclass of ``ElementTree.ParseError``, so callers that already report
    "invalid feed" for malformed XML report these the same way.
    """


def _refuse_dtd(*_args) -> None:
    raise UnsafeFeedError("the feed declares a DTD (<!DOCTYPE ...>); refused")


def parse_feed(data: bytes) -> ET.Element:
    """Parse an untrusted OPDS (Atom) feed.

    OPDS feeds never need a DTD. A pre-pass with a bare expat parser (no tree
    built) raises on the first ``<!DOCTYPE``, before any entity declaration
    is read, so entity expansion ("billion laughs") and external entities
    cannot happen whatever the expat version. Only then is the tree parsed.
    """
    if len(data) > MAX_FEED_BYTES:
        raise UnsafeFeedError(f"the feed exceeds the {MAX_FEED_BYTES >> 20} MiB limit")
    probe = expat.ParserCreate()
    probe.StartDoctypeDeclHandler = _refuse_dtd
    probe.EntityDeclHandler = _refuse_dtd
    probe.ExternalEntityRefHandler = _refuse_dtd
    try:
        probe.Parse(data, True)
    except expat.ExpatError as exc:
        raise ET.ParseError(str(exc)) from exc
    return ET.fromstring(data)


def _read_capped(chunks, max_bytes: int) -> bytes:
    buf = bytearray()
    for chunk in chunks:
        buf += chunk
        if len(buf) > max_bytes:
            raise UnsafeFeedError(f"the feed exceeds the {max_bytes >> 20} MiB limit")
    return bytes(buf)


def fetch_feed(url: str, *, client, max_bytes: int = MAX_FEED_BYTES) -> bytes:
    """GET a feed document with a size cap (sync httpx client)."""
    with client.stream("GET", url) as response:
        response.raise_for_status()
        return _read_capped(response.iter_bytes(), max_bytes)


async def afetch_feed(url: str, *, client, max_bytes: int = MAX_FEED_BYTES) -> bytes:
    """Async twin of :func:`fetch_feed` for ``httpx.AsyncClient``."""
    async with client.stream("GET", url) as response:
        response.raise_for_status()
        buf = bytearray()
        async for chunk in response.aiter_bytes():
            buf += chunk
            if len(buf) > max_bytes:
                raise UnsafeFeedError(f"the feed exceeds the {max_bytes >> 20} MiB limit")
        return bytes(buf)


def find_child(entry, *tags: str, ns: Optional[Mapping[str, str]] = None):
    """First matching child element. ``Element`` truthiness is its child count,
    so ``a.find(x) or a.find(y)`` drops a found leaf element (book-B-B28)."""
    for tag in tags:
        found = entry.find(tag, ns or {})
        if found is not None:
            return found
    return None


# --------------------------------------------------------------------------
# ISBN lookups
# --------------------------------------------------------------------------

GOOGLE_BOOKS_URL = "https://www.googleapis.com/books/v1/volumes?q=isbn:{isbn}"
OPEN_LIBRARY_URL = "https://openlibrary.org/api/books?bibkeys=ISBN:{isbn}&format=json&jscmd=data"


def isbn_to_13(isbn: str) -> Optional[str]:
    """Normalize an ISBN-10 or ISBN-13 to ISBN-13 (no check of the 13 digit)."""
    from .ident import normalize_isbn

    norm = normalize_isbn(isbn)
    if len(norm) == 13 and norm.isdigit():
        return norm
    if len(norm) == 10 and norm[:9].isdigit():
        core = "978" + norm[:9]
        total = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(core))
        return core + str((10 - total % 10) % 10)
    return None


def validate_isbn(raw: str) -> str:
    """Return the normalized ISBN or raise :class:`RemoteImportError`."""
    from .ident import normalize_isbn

    norm = normalize_isbn(raw)
    if len(norm) not in (10, 13) or not norm[:-1].isdigit():
        raise RemoteImportError("Invalid ISBN. Must be 10 or 13 digits.")
    return norm


def parse_google_books(data: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """Map a Google Books volumes response to import metadata."""
    if not data or not data.get("totalItems") or not data.get("items"):
        return None
    volume = data["items"][0].get("volumeInfo") or {}
    if not volume.get("title"):
        return None
    return {
        "title": volume.get("title"),
        "subtitle": volume.get("subtitle"),
        "creators": [a for a in volume.get("authors") or [] if a],
        "publisher": volume.get("publisher"),
        "date": volume.get("publishedDate"),
        "description": volume.get("description"),
        "page_count": volume.get("pageCount"),
        "language": volume.get("language"),
        "subjects": [s for s in volume.get("categories") or [] if s],
    }


def parse_open_library(data: Mapping[str, Any], isbn: str) -> Optional[Dict[str, Any]]:
    """Map an Open Library ``jscmd=data`` response to import metadata."""
    book = (data or {}).get(f"ISBN:{isbn}")
    if not book or not book.get("title"):
        return None
    publishers = book.get("publishers") or []
    return {
        "title": book.get("title"),
        "subtitle": book.get("subtitle"),
        "creators": [a.get("name") for a in book.get("authors") or [] if a.get("name")],
        "publisher": publishers[0].get("name") if publishers else None,
        "date": book.get("publish_date"),
        "description": None,
        "page_count": book.get("number_of_pages"),
        "language": None,
        "subjects": [s.get("name") for s in book.get("subjects") or [] if s.get("name")],
    }


def lookup_isbn(isbn: str, client) -> Optional[Dict[str, Any]]:
    """Google Books, then Open Library (sync httpx client)."""
    response = client.get(GOOGLE_BOOKS_URL.format(isbn=isbn))
    metadata = parse_google_books(response.json()) if response.status_code == 200 else None
    if metadata is None:
        response = client.get(OPEN_LIBRARY_URL.format(isbn=isbn))
        if response.status_code == 200:
            metadata = parse_open_library(response.json(), isbn)
    return metadata


async def alookup_isbn(isbn: str, client) -> Optional[Dict[str, Any]]:
    """Async twin of :func:`lookup_isbn`."""
    response = await client.get(GOOGLE_BOOKS_URL.format(isbn=isbn))
    metadata = parse_google_books(response.json()) if response.status_code == 200 else None
    if metadata is None:
        response = await client.get(OPEN_LIBRARY_URL.format(isbn=isbn))
        if response.status_code == 200:
            metadata = parse_open_library(response.json(), isbn)
    return metadata


def find_book_by_isbn(session, isbn: str):
    """An existing book (archived ones included) carrying this ISBN.

    Matches an ``isbn`` identifier row (formatting and ISBN-10/13 variants
    agree) or the canonical ``isbn_<n>`` unique_id.
    """
    from sqlalchemy import func

    from .db.models import Book, Identifier
    from .ident import compute_unique_id

    target = isbn_to_13(isbn) or isbn
    rows = (
        session.query(Identifier)
        .filter(func.lower(Identifier.scheme).in_(("isbn", "isbn10", "isbn13", "isbn-10", "isbn-13")))
        .all()
    )
    for row in rows:
        if row.value and (isbn_to_13(row.value) or row.value) == target and row.book is not None:
            return row.book
    for candidate in {isbn, target}:
        uid = compute_unique_id({"identifiers": {"isbn": candidate}})
        book = session.query(Book).filter_by(unique_id=uid).first()
        if book is not None:
            return book
    return None


def create_book_from_isbn(lib, isbn: str, metadata: Dict[str, Any]) -> Tuple[Any, bool]:
    """Return ``(book, created)`` for a looked-up ISBN (metadata only, no file)."""
    from .ident import compute_unique_id
    from .services.text_extraction import reindex_book_metadata

    isbn = validate_isbn(isbn)
    existing = find_book_by_isbn(lib.session, isbn)
    if existing is not None:
        return existing, False

    metadata = dict(metadata)
    metadata["identifiers"] = {"isbn": isbn}
    unique_id = compute_unique_id(metadata)
    book = lib.import_service._create_book(metadata, unique_id)
    lib.session.flush()
    reindex_book_metadata(lib.session, book.id)
    lib.session.commit()
    return book, True
