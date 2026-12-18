"""
Web server for book-memex library management.

Provides a REST API and web interface for managing ebook libraries.
"""

from pathlib import Path
from typing import Optional, List
import tempfile
import shutil

from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Query
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse
from starlette.requests import Request
from starlette.templating import Jinja2Templates
from starlette.staticfiles import StaticFiles
from pydantic import BaseModel, Field



from .library_db import Library
from .extract_metadata import extract_metadata
from .services.marginalia_service import MarginaliaService
from .services.reading_session_service import ReadingSessionService
from .db.models import PersonalMetadata
from .core.fts import safe_fts_query
from .exports.html_safety import json_for_script
from .eager import preload_books
from .request_session import RequestSessionRoute, release_thread_session, set_served_library
from . import remote_import
from .web_security import GuardConfig, LocalRequestGuard, LOOPBACK_NAMES, is_loopback_host
from . import opds


# Pydantic models for API
class BookResponse(BaseModel):
    id: int
    title: str
    subtitle: Optional[str]
    authors: List[str]
    language: Optional[str]
    publisher: Optional[str]
    publication_date: Optional[str]
    series: Optional[str]
    series_index: Optional[float]
    description: Optional[str]
    subjects: List[str]
    files: List[dict]
    rating: Optional[float]
    favorite: bool
    reading_status: str
    tags: List[str]
    cover_path: Optional[str]


class BookUpdateRequest(BaseModel):
    title: Optional[str] = None
    subtitle: Optional[str] = None
    language: Optional[str] = None
    publisher: Optional[str] = None
    publication_date: Optional[str] = None
    description: Optional[str] = None
    rating: Optional[float] = None
    favorite: Optional[bool] = None
    reading_status: Optional[str] = None
    tags: Optional[List[str]] = None


class LibraryStats(BaseModel):
    total_books: int
    total_authors: int
    total_subjects: int
    total_files: int
    total_size_mb: float
    languages: List[str]
    formats: List[str]
    favorites_count: int = 0
    reading_count: int = 0
    completed_count: int = 0


class PaginatedBooksResponse(BaseModel):
    items: List[BookResponse]
    total: int
    offset: int
    limit: int


class FolderImportRequest(BaseModel):
    folder_path: str
    recursive: bool = True
    extensions: str = "pdf,epub,mobi,azw3,txt"
    limit: Optional[int] = None
    extract_text: bool = True
    extract_cover: bool = True


class CalibreImportRequest(BaseModel):
    calibre_path: str
    limit: Optional[int] = None


class ImportProgress(BaseModel):
    total: int
    imported: int
    failed: int
    current_file: Optional[str] = None
    status: str  # "running", "completed", "failed"
    errors: List[str] = []


class URLImportRequest(BaseModel):
    url: str
    extract_text: bool = True
    extract_cover: bool = True


class OPDSImportRequest(BaseModel):
    opds_url: str
    limit: Optional[int] = None
    extract_text: bool = True
    extract_cover: bool = True


class ISBNImportRequest(BaseModel):
    isbn: str


# View-related models
class ViewResponse(BaseModel):
    name: str
    description: Optional[str]
    builtin: bool
    count: Optional[int]
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class ViewDetailResponse(BaseModel):
    name: str
    description: Optional[str]
    builtin: bool
    definition: dict
    count: Optional[int]


class ViewCreateRequest(BaseModel):
    name: str
    description: Optional[str] = None
    definition: Optional[dict] = None
    # Shorthand filters if definition not provided
    subject: Optional[str] = None
    author: Optional[str] = None
    favorite: Optional[bool] = None
    reading_status: Optional[str] = None


class ViewUpdateRequest(BaseModel):
    description: Optional[str] = None
    definition: Optional[dict] = None


class ViewOverrideRequest(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    position: Optional[int] = None


# Marginalia-related models
class MarginaliaCreate(BaseModel):
    book_ids: List[int] = Field(default_factory=list)
    content: Optional[str] = None
    highlighted_text: Optional[str] = None
    page_number: Optional[int] = None
    position: Optional[dict] = None
    category: Optional[str] = None
    color: Optional[str] = None
    pinned: bool = False


class MarginaliaUpdate(BaseModel):
    content: Optional[str] = None
    highlighted_text: Optional[str] = None
    category: Optional[str] = None
    color: Optional[str] = None
    pinned: Optional[bool] = None


class MarginaliaOut(BaseModel):
    uuid: str
    uri: str
    content: Optional[str]
    highlighted_text: Optional[str]
    page_number: Optional[int]
    position: Optional[dict]
    category: Optional[str]
    color: Optional[str]
    pinned: bool
    scope: str
    archived_at: Optional[str]
    created_at: str
    updated_at: str
    book_ids: List[int]

    @classmethod
    def from_orm(cls, m) -> "MarginaliaOut":
        return cls(
            uuid=m.uuid,
            uri=m.uri,
            content=m.content,
            highlighted_text=m.highlighted_text,
            page_number=m.page_number,
            position=m.position,
            category=m.category,
            color=m.color,
            pinned=bool(m.pinned),
            scope=m.scope,
            archived_at=m.archived_at.isoformat() if m.archived_at else None,
            created_at=m.created_at.isoformat(),
            updated_at=m.updated_at.isoformat() if m.updated_at else m.created_at.isoformat(),
            book_ids=[b.id for b in m.books],
        )


# Reading-session payloads ----------------------------------------------------

class StartSessionIn(BaseModel):
    book_id: int
    start_anchor: Optional[dict] = None


class EndSessionIn(BaseModel):
    end_anchor: Optional[dict] = None


class ReadingSessionOut(BaseModel):
    uuid: str
    uri: str
    book_id: int
    start_time: str
    end_time: Optional[str]
    start_anchor: Optional[dict]
    end_anchor: Optional[dict]
    pages_read: Optional[int]
    archived_at: Optional[str]

    @classmethod
    def from_orm(cls, rs) -> "ReadingSessionOut":
        return cls(
            uuid=rs.uuid,
            uri=rs.uri,
            book_id=rs.book_id,
            start_time=rs.start_time.isoformat(),
            end_time=rs.end_time.isoformat() if rs.end_time else None,
            start_anchor=rs.start_anchor,
            end_anchor=rs.end_anchor,
            pages_read=rs.pages_read,
            archived_at=rs.archived_at.isoformat() if rs.archived_at else None,
        )


# Reading-progress payloads ---------------------------------------------------

class ProgressIn(BaseModel):
    book_id: int
    anchor: dict
    percentage: Optional[float] = Field(default=None, ge=0, le=100)


class ProgressOut(BaseModel):
    book_id: int
    anchor: Optional[dict]
    percentage: Optional[float]
    updated_at: Optional[str]


# Content search response model -------------------------------------------

class ContentSearchHit(BaseModel):
    content_id: int
    book_id: int
    book_uri: str
    uri: str  # book_uri plus the position fragment (the hit's own address)
    segment_type: str
    segment_index: int
    title: Optional[str]
    anchor: dict
    fragment: str
    snippet: str
    rank: float


# Global library instance
_library: Optional[Library] = None
_library_path: Optional[Path] = None


def get_library() -> Library:
    """The library, with a fresh session for this request.

    Every route calls this once, first, on its own thread; see
    :mod:`book_memex.request_session` (book-B-B20).
    """
    if _library is None:
        raise HTTPException(status_code=500, detail="Library not initialized")
    release_thread_session()
    return _library


def init_library(library_path: Path):
    """Open an existing library for the server.

    The server never creates a library: a path without ``library.db`` raises
    :class:`book_memex.open_guard.NotALibraryError` (book-B-B13). It never
    migrates one either: a pending schema migration raises
    :class:`book_memex.open_guard.MigrationPendingError`, naming ``book-memex
    lib migrate``, which snapshots first (book-B review B-R2).
    """
    from .open_guard import open_existing

    global _library, _library_path
    _library = open_existing(Path(library_path), migrate=False)
    _library_path = _library.library_path
    set_served_library(_library)


def _rest_view_service(lib: Library):
    """ViewService for a request. ``{sql: ...}`` selectors get the contract
    C12 deadline here, so a heavy user view cannot hold a worker thread; the
    CLI runs them unbounded (review B-R6)."""
    from .views import ViewService
    from .views.dsl import ViewEvaluator

    return ViewService(lib.session, sql_deadline_s=ViewEvaluator.SQL_SELECTOR_DEADLINE_S)


def set_library(library: Library):
    """Set the library instance directly (for testing)."""
    global _library, _library_path
    _library = library
    _library_path = library.library_path
    set_served_library(library)


def create_app(
    library_path: Path,
    *,
    allow_remote: bool = False,
    bind_host: Optional[str] = None,
) -> FastAPI:
    """Create FastAPI application with initialized library.

    ``allow_remote`` lifts the Host-header check (the server was deliberately
    exposed to the network). Otherwise only loopback host names, plus the
    loopback ``bind_host`` itself, are accepted. The Origin check on
    state-changing requests applies in both modes.
    """
    configure_guard(allow_remote=allow_remote, bind_host=bind_host)

    # Initialize library
    init_library(library_path)

    # Initialize OPDS with the same library
    opds.set_library(_library)

    # Return the pre-configured app with all routes
    return app


# Environment variables the `serve --reload` factory reads (uvicorn's reloader
# re-imports the app in a child process, so it needs an import string).
ENV_SERVE_LIBRARY = "BOOK_MEMEX_SERVE_LIBRARY"
ENV_SERVE_ALLOW_REMOTE = "BOOK_MEMEX_SERVE_ALLOW_REMOTE"
ENV_SERVE_HOST = "BOOK_MEMEX_SERVE_HOST"


def create_app_from_env() -> FastAPI:
    """App factory for ``uvicorn --factory`` (used by ``serve --reload``)."""
    import os

    library = os.environ.get(ENV_SERVE_LIBRARY)
    if not library:
        raise RuntimeError(f"{ENV_SERVE_LIBRARY} is not set")
    return create_app(
        Path(library),
        allow_remote=os.environ.get(ENV_SERVE_ALLOW_REMOTE) == "1",
        bind_host=os.environ.get(ENV_SERVE_HOST) or None,
    )


# Create FastAPI app
app = FastAPI(
    title="book-memex Library Manager",
    description="Web interface for managing ebook libraries",
    version="1.0.0"
)
# Each handler gets a fresh session and closes it on return (book-B-B20).
app.router.route_class = RequestSessionRoute

# The API is same-origin only. The web UI and the reader are served by this
# app, OPDS clients are not browsers, and no other frontend exists, so there is
# no CORS middleware and no trusted foreign origin. An earlier fixed list
# (localhost/127.0.0.1 on ports 3000 and 8000) let any page served from those
# ports, such as a JS dev server or Grafana, read the library and drive the
# destructive API whatever port book-memex itself ran on (book-B review R2).
# Protection: the LocalRequestGuard below (Host allowlist against DNS
# rebinding, Origin check on state-changing requests against CSRF), the
# browser's same-origin policy for reads, and the loopback bind default
# (`book-memex serve --allow-remote` is required to expose the API).
guard_config = GuardConfig()
# Added last, so it runs first (outermost).
app.add_middleware(LocalRequestGuard, config=guard_config)


def configure_guard(*, allow_remote: bool = False, bind_host: Optional[str] = None) -> None:
    """Reset the request guard for a launch (see :mod:`book_memex.web_security`)."""
    guard_config.allowed_hosts = set(LOOPBACK_NAMES)
    guard_config.any_host = bool(allow_remote)
    if bind_host and is_loopback_host(bind_host):
        guard_config.allowed_hosts.add(bind_host.strip().lower().strip("[]"))


# Include OPDS router
app.include_router(opds.router)

# Static files and Jinja2 templates for the browser reader
_SERVER_DIR = Path(__file__).parent / "server"
app.mount("/static", StaticFiles(directory=str(_SERVER_DIR / "static")), name="reader-static")
_templates = Jinja2Templates(directory=str(_SERVER_DIR / "templates"))

# MIME types for reader file streaming
_READER_MIME = {
    "epub": "application/epub+zip",
    "pdf": "application/pdf",
    "txt": "text/plain",
}


def _safe_json_for_script(obj) -> str:
    """JSON-encode for inline embedding inside an HTML <script> block.

    Thin alias of the shared :func:`book_memex.exports.html_safety.json_for_script`
    so the reader and every HTML exporter escape the same way.
    """
    return json_for_script(obj)


@app.get("/read/{book_id}")
def read_book(request: Request, book_id: int):
    """Serve the browser reader for a book."""
    lib = get_library()
    book = lib.get_book(book_id)
    if not book:
        raise HTTPException(status_code=404, detail="Book not found")

    pf = book.primary_file
    if pf is None:
        return _templates.TemplateResponse(request, "reader_error.html", {
            "error_title": "No readable file",
            "error_message": "This book has no files attached. Import a file first.",
        }, headers=_READER_HEADERS)

    fmt = pf.format.lower()
    if fmt not in ("epub", "pdf"):
        return _templates.TemplateResponse(request, "reader_error.html", {
            "error_title": "Format not supported",
            "error_message": f"Format \"{fmt}\" is not supported in the reader. "
                             "Only EPUB and PDF files can be opened.",
        }, headers=_READER_HEADERS)

    author = ", ".join(a.name for a in book.authors) if book.authors else "Unknown"
    book_json = _safe_json_for_script({
        "id": book.id,
        "unique_id": book.unique_id,
        "format": fmt,
        "file_url": f"/read/{book.id}/file",
        "title": book.title,
        "author": author,
    })
    return _templates.TemplateResponse(request, "reader.html", {
        "title": book.title,
        "format": fmt,
        "book_json": book_json,
    }, headers=_READER_HEADERS)


@app.get("/read/{book_id}/file")
def reader_file(book_id: int):
    """Stream the book's primary file for the reader."""
    lib = get_library()
    book = lib.get_book(book_id)
    if not book:
        raise HTTPException(status_code=404, detail="Book not found")

    pf = book.primary_file
    if pf is None or _library_path is None:
        raise HTTPException(status_code=404, detail="File not found")

    file_path = _library_path / pf.path
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found on disk")

    mime = _READER_MIME.get(pf.format.lower(), "application/octet-stream")
    return FileResponse(str(file_path), media_type=mime)


# Content-Security-Policy for the management SPA. The page loads its script
# and styles from /static and carries no inline script, event handler or style
# attribute (event delegation in app.js), so nothing inline may run or apply.
# The policy also blocks loading scripts, frames or objects from elsewhere,
# sending data to other origins (connect-src/img-src/form-action), <base>
# hijacking, and being framed.
SPA_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data: blob:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


# Content-Security-Policy for the browser reader (/read/{id}). Same idea as
# SPA_CSP: scripts only from this origin, and the book data travels in a
# non-executed JSON block. Styles allow 'unsafe-inline' because EPUB.js renders
# chapters (with their own style attributes and <style> elements) into
# same-origin frames that inherit this policy, and applies reader themes the
# same way; EPUB scripts stay blocked. Frames and images may use blob: URLs,
# which EPUB.js creates for chapters and their images, and base-uri is 'self'
# because EPUB.js gives each chapter a <base> at its path inside the book.
# PDF.js runs its worker from /static/vendor.
READER_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data: blob:; "
    "connect-src 'self'; "
    "frame-src 'self' blob:; "
    "worker-src 'self' blob:; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)
_READER_HEADERS = {
    "Content-Security-Policy": READER_CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


@app.get("/", response_class=HTMLResponse)
def root():
    """Serve the main web interface."""
    return HTMLResponse(
        get_web_interface(),
        headers={
            "Content-Security-Policy": SPA_CSP,
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )


@app.get("/api/books", response_model=PaginatedBooksResponse)
def list_books(
    limit: int = Query(50, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    search: Optional[str] = None,
    author: Optional[str] = None,
    subject: Optional[str] = None,
    language: Optional[str] = None,
    favorite: Optional[bool] = None,
    reading_status: Optional[str] = None,
    format_filter: Optional[str] = None,
    sort_by: Optional[str] = Query(None, alias="sort"),
    sort_order: Optional[str] = Query("asc", alias="order"),
    min_rating: Optional[float] = Query(None, alias="rating")
):
    """List books with filtering, sorting, and pagination."""
    lib = get_library()

    query = lib.query()

    # Apply filters BEFORE pagination
    if author:
        query = query.filter_by_author(author)
    if subject:
        query = query.filter_by_subject(subject)
    if language:
        query = query.filter_by_language(language)
    if favorite is not None:
        query = query.filter_by_favorite(favorite)
    if reading_status:
        query = query.filter_by_reading_status(reading_status)
    if format_filter:
        query = query.filter_by_format(format_filter)
    if min_rating is not None:
        query = query.filter_by_rating(int(min_rating))
    if search:
        query = query.filter_by_text(search)

    # Get total count BEFORE pagination
    total = query.count()

    # Apply sorting before pagination
    if sort_by:
        desc = (sort_order == "desc")
        query = query.order_by(sort_by, desc=desc)
    else:
        # Default sort by title
        query = query.order_by("title", desc=False)

    # Apply pagination AFTER all filters and sorting
    query = query.limit(limit).offset(offset)
    books = preload_books(lib.session, query.all())

    # Convert to paginated response format
    return PaginatedBooksResponse(
        items=[_book_to_response(book) for book in books],
        total=total,
        offset=offset,
        limit=limit
    )


@app.get("/api/books/{book_id}", response_model=BookResponse)
def get_book(book_id: int):
    """Get a specific book by ID."""
    lib = get_library()
    book = lib.get_book(book_id)

    if not book:
        raise HTTPException(status_code=404, detail="Book not found")

    return _book_to_response(book)


@app.patch("/api/books/{book_id}")
def update_book(book_id: int, update: BookUpdateRequest):
    """Update book metadata."""
    lib = get_library()
    book = lib.get_book(book_id)

    if not book:
        raise HTTPException(status_code=404, detail="Book not found")

    # Update fields
    if update.title is not None:
        book.title = update.title
    if update.subtitle is not None:
        book.subtitle = update.subtitle
    if update.language is not None:
        book.language = update.language
    if update.publisher is not None:
        book.publisher = update.publisher
    if update.publication_date is not None:
        book.publication_date = update.publication_date
    if update.description is not None:
        book.description = update.description

    # Update personal metadata
    # Handle reading status and rating together to avoid multiple calls
    if update.reading_status is not None or update.rating is not None:
        current_status = book.personal.reading_status if book.personal else 'unread'
        new_status = update.reading_status if update.reading_status is not None else current_status
        lib.update_reading_status(book_id, status=new_status, rating=update.rating)

    if update.favorite is not None:
        lib.set_favorite(book_id, update.favorite)

    if update.tags is not None:
        # Clear existing tags and add new ones
        if book.personal and book.personal.personal_tags:
            lib.remove_tags(book_id, book.personal.personal_tags)
        if update.tags:
            lib.add_tags(book_id, update.tags)

    # Keep the (non-trigger-maintained) metadata FTS index in sync when a
    # searchable field changed; otherwise search returns the old text.
    if update.title is not None or update.description is not None:
        from .services.text_extraction import reindex_book_metadata
        reindex_book_metadata(lib.session, book_id)

    lib.session.commit()

    # Refresh and return
    lib.session.refresh(book)
    return _book_to_response(book)


@app.delete("/api/books/{book_id}")
def delete_book(
    book_id: int,
    hard: bool = Query(False),
    delete_files: bool = Query(False),
):
    """Delete a book from the library.

    Soft delete by default (sets ``archived_at``): the book is hidden from
    default queries but its reading sessions, personal metadata, and
    marginalia links survive and its ``book-memex://book/<id>`` URI keeps
    resolving. Pass ``?hard=true`` to physically delete the row (cascading
    children). ``delete_files`` only unlinks files when combined with
    ``hard=true`` (a soft delete leaves files in place for a lossless
    restore).
    """
    lib = get_library()
    book = lib.get_book(book_id, include_archived=True)

    if not book:
        raise HTTPException(status_code=404, detail="Book not found")

    if not hard:
        lib.delete_book(book_id)  # soft delete (sets archived_at)
        return {"message": "Book archived", "hard": False}

    lib.delete_book(book_id, hard=True, delete_files=delete_files)
    return {"message": "Book deleted successfully", "hard": True}


@app.post("/api/books/{book_id}/restore", response_model=BookResponse)
def restore_book(book_id: int):
    """Restore a soft-deleted (archived) book (book-B-B16)."""
    from .core.soft_delete import restore as _restore_row

    lib = get_library()
    book = lib.get_book(book_id, include_archived=True)
    if not book:
        raise HTTPException(status_code=404, detail="Book not found")
    if book.archived_at is not None:
        _restore_row(lib.session, book)
        lib.session.commit()
    return _book_to_response(book)


@app.post("/api/books/import")
def import_book(
    file: UploadFile = File(...),
    extract_text: bool = Form(True),
    extract_cover: bool = Form(True)
):
    """Import a new book file."""
    lib = get_library()

    # Keep the uploaded file's own name (in a private temp dir) so a book
    # without embedded metadata is titled after it, not after "tmpab12cd",
    # and untitled uploads no longer merge into one book (book-B-M1).
    with remote_import.download_dir() as tmp_dir:
        tmp_path = tmp_dir / remote_import.safe_filename(file.filename, default="upload")
        with open(tmp_path, "wb") as out:
            shutil.copyfileobj(file.file, out)
        book = remote_import.import_local_file(
            lib, tmp_path, extract_text=extract_text, extract_cover=extract_cover,
            extractor=extract_metadata,
        )

    if not book:
        raise HTTPException(status_code=400, detail="Failed to import book")
    return _imported_book_response(lib, book)


@app.post("/api/books/import/folder")
def import_folder(request: FolderImportRequest):
    """Import books from a folder."""
    lib = get_library()
    folder_path = Path(request.folder_path)

    if not folder_path.exists():
        raise HTTPException(status_code=400, detail=f"Folder not found: {folder_path}")

    if not folder_path.is_dir():
        raise HTTPException(status_code=400, detail=f"Not a directory: {folder_path}")

    # Parse extensions
    extensions = [ext.strip().lower() for ext in request.extensions.split(",")]

    # Find all matching files
    files = []
    if request.recursive:
        for ext in extensions:
            files.extend(folder_path.rglob(f"*.{ext}"))
    else:
        for ext in extensions:
            files.extend(folder_path.glob(f"*.{ext}"))

    # Apply limit if specified
    if request.limit:
        files = files[:request.limit]

    # Import books
    results = {
        "total": len(files),
        "imported": 0,
        "duplicates": 0,
        "archived": 0,
        "failed": 0,
        "errors": [],
        "books": []
    }

    for file_path in files:
        try:
            metadata = extract_metadata(str(file_path))
            book = lib.add_book(
                file_path,
                metadata=metadata,
                extract_text=request.extract_text,
                extract_cover=request.extract_cover
            )
            if book:
                _tally_import(results, _imported_book_response(lib, book))
            else:
                results["failed"] += 1
                results["errors"].append(f"Failed to import: {file_path.name}")
        except Exception as e:
            results["failed"] += 1
            results["errors"].append(f"{file_path.name}: {str(e)}")

    return results


@app.post("/api/books/import/calibre")
def import_calibre(request: CalibreImportRequest):
    """Import books from a Calibre library."""
    from .calibre_import import import_calibre_library

    lib = get_library()
    calibre_path = Path(request.calibre_path)

    if not calibre_path.exists():
        raise HTTPException(status_code=400, detail=f"Calibre library not found: {calibre_path}")

    # Check for Calibre metadata database
    metadata_db = calibre_path / "metadata.db"
    if not metadata_db.exists():
        raise HTTPException(status_code=400, detail="Not a valid Calibre library (metadata.db not found)")

    try:
        results = import_calibre_library(
            calibre_path,
            lib,
            limit=request.limit
        )
        return {
            "total": results.get("total", 0),
            "imported": results.get("imported", 0),
            "duplicates": results.get("duplicates", 0),
            "archived": results.get("archived", 0),
            "failed": results.get("failed", 0),
            "errors": results.get("errors", [])
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Calibre import failed: {str(e)}")


@app.post("/api/books/import/url")
async def import_from_url(request: URLImportRequest):
    """Import an ebook from a URL."""
    import httpx

    lib = get_library()
    url = request.url.strip()

    # Validate URL
    if not url.startswith(('http://', 'https://')):
        raise HTTPException(status_code=400, detail="Invalid URL. Must start with http:// or https://")

    try:
        # Streamed into a private temp dir with a size cap; removed on every
        # path (book-B-B25).
        with remote_import.download_dir() as tmp_dir:
            async with httpx.AsyncClient(follow_redirects=True, timeout=60.0) as client:
                tmp_path = await remote_import.adownload(url, tmp_dir, client=client)
            book = remote_import.import_local_file(
                lib, tmp_path,
                extract_text=request.extract_text,
                extract_cover=request.extract_cover,
                extractor=extract_metadata,
            )
    except HTTPException:
        raise
    except remote_import.RemoteImportError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except httpx.HTTPError as e:
        raise HTTPException(status_code=400, detail=f"Failed to download file: {str(e)}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Import failed: {str(e)}")

    if not book:
        raise HTTPException(status_code=400, detail="Failed to import book from URL")
    return _imported_book_response(lib, book)


@app.post("/api/books/import/opds")
async def import_from_opds(request: OPDSImportRequest):
    """Import books from an OPDS catalog feed."""
    import httpx
    import xml.etree.ElementTree as ET

    lib = get_library()
    opds_url = request.opds_url.strip()

    if not opds_url.startswith(('http://', 'https://')):
        raise HTTPException(status_code=400, detail="Invalid URL. Must start with http:// or https://")

    results = {
        "total": 0,
        "imported": 0,
        "duplicates": 0,
        "archived": 0,
        "failed": 0,
        "errors": [],
        "books": []
    }

    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
            # Fetch OPDS feed
            feed = await remote_import.afetch_feed(opds_url, client=client)

            # Parse the OPDS (Atom) feed; a DTD or an oversized feed is refused.
            root = remote_import.parse_feed(feed)

            # OPDS uses Atom namespace
            ns = {
                'atom': 'http://www.w3.org/2005/Atom',
                'opds': 'http://opds-spec.org/2010/catalog',
                'dc': 'http://purl.org/dc/elements/1.1/'
            }

            entries = root.findall('.//atom:entry', ns)
            if not entries:
                # Try without namespace (some feeds don't use it properly)
                entries = root.findall('.//entry')

            if request.limit:
                entries = entries[:request.limit]

            results["total"] = len(entries)

            for entry in entries:
                try:
                    # Find acquisition link (the actual book file)
                    acquisition_link = None
                    for link in entry.findall('atom:link', ns) or entry.findall('link'):
                        rel = link.get('rel', '')
                        href = link.get('href', '')
                        link_type = link.get('type', '')

                        # Look for acquisition links
                        if 'acquisition' in rel and href:
                            # Prefer epub, then pdf
                            if 'epub' in link_type:
                                acquisition_link = href
                                break
                            elif 'pdf' in link_type and not acquisition_link:
                                acquisition_link = href

                    if not acquisition_link:
                        results["failed"] += 1
                        title_el = remote_import.find_child(entry, 'atom:title', 'title', ns=ns)
                        title = (title_el.text or 'Unknown') if title_el is not None else 'Unknown'
                        results["errors"].append(f"No download link found for: {title}")
                        continue

                    # Make URL absolute if needed
                    if not acquisition_link.startswith(('http://', 'https://')):
                        from urllib.parse import urljoin
                        acquisition_link = urljoin(opds_url, acquisition_link)

                    # Download and import (private temp dir, always removed)
                    with remote_import.download_dir() as tmp_dir:
                        tmp_path = await remote_import.adownload(
                            acquisition_link, tmp_dir, client=client, default_ext='.epub'
                        )
                        book = remote_import.import_local_file(
                            lib, tmp_path,
                            extract_text=request.extract_text,
                            extract_cover=request.extract_cover,
                            extractor=extract_metadata,
                        )

                    if book:
                        _tally_import(results, _imported_book_response(lib, book))
                    else:
                        results["failed"] += 1

                except Exception as e:
                    results["failed"] += 1
                    results["errors"].append(str(e))

        return results

    except HTTPException:
        raise
    except httpx.HTTPError as e:
        raise HTTPException(status_code=400, detail=f"Failed to fetch OPDS feed: {str(e)}")
    except ET.ParseError as e:
        raise HTTPException(status_code=400, detail=f"Invalid OPDS feed format: {str(e)}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"OPDS import failed: {str(e)}")


@app.post("/api/books/import/isbn")
async def import_from_isbn(request: ISBNImportRequest):
    """Create a book entry from ISBN lookup (metadata only, no file).

    Returns the existing book when the ISBN is already in the library (an
    ``isbn`` identifier row or the canonical ``isbn_<n>`` id), so repeating
    the request is safe. New books get the canonical id (book-B-B27).
    """
    import httpx

    lib = get_library()
    try:
        isbn = remote_import.validate_isbn(request.isbn)
    except remote_import.RemoteImportError as e:
        raise HTTPException(status_code=400, detail=str(e))

    existing = remote_import.find_book_by_isbn(lib.session, isbn)
    if existing is not None:
        return _book_to_response(existing)

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            metadata = await remote_import.alookup_isbn(isbn, client)
    except httpx.HTTPError as e:
        raise HTTPException(status_code=400, detail=f"Failed to lookup ISBN: {str(e)}")

    if not metadata:
        raise HTTPException(status_code=404, detail=f"No book found for ISBN: {isbn}")

    try:
        book, _created = remote_import.create_book_from_isbn(lib, isbn, metadata)
    except Exception as e:
        lib.session.rollback()
        raise HTTPException(status_code=500, detail=f"ISBN import failed: {str(e)}")
    return _book_to_response(book)


@app.get("/api/books/{book_id}/files/{file_format}")
def download_file(book_id: int, file_format: str):
    """Download a book file."""
    lib = get_library()
    book = lib.get_book(book_id)

    if not book:
        raise HTTPException(status_code=404, detail="Book not found")

    # Find file with matching format
    book_file = next((f for f in book.files if f.format.lower() == file_format.lower()), None)

    if not book_file or not _library_path:
        raise HTTPException(status_code=404, detail="File not found")

    file_path = _library_path / book_file.path

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found on disk")

    return FileResponse(
        file_path,
        media_type="application/octet-stream",
        filename=f"{book.title}.{file_format}"
    )


@app.get("/api/books/{book_id}/cover")
def get_cover(book_id: int):
    """Get the cover image for a book."""
    lib = get_library()
    book = lib.get_book(book_id)

    if not book:
        raise HTTPException(status_code=404, detail="Book not found")

    # Find primary cover
    if not book.covers:
        raise HTTPException(status_code=404, detail="No cover available")

    primary_cover = next((c for c in book.covers if c.is_primary), book.covers[0])

    if not _library_path:
        raise HTTPException(status_code=500, detail="Library path not initialized")

    cover_path = _library_path / primary_cover.path

    if not cover_path.exists():
        raise HTTPException(status_code=404, detail="Cover file not found on disk")

    return FileResponse(
        cover_path,
        media_type="image/png",
        filename=f"cover_{book_id}.png"
    )


@app.get("/api/stats", response_model=LibraryStats)
def get_stats():
    """Get library statistics."""
    lib = get_library()
    stats = lib.stats()

    # Calculate total size from all files
    from .db.models import File, PersonalMetadata
    from sqlalchemy import func
    total_size = lib.session.query(func.sum(File.size_bytes)).scalar() or 0

    # Get favorites count
    favorites_count = lib.session.query(func.count(PersonalMetadata.id)).filter(
        PersonalMetadata.favorite == True
    ).scalar() or 0

    # Convert language/format dicts to lists
    languages = list(stats['languages'].keys()) if isinstance(stats['languages'], dict) else stats['languages']
    formats = list(stats['formats'].keys()) if isinstance(stats['formats'], dict) else stats['formats']

    return LibraryStats(
        total_books=stats['total_books'],
        total_authors=stats['total_authors'],
        total_subjects=stats['total_subjects'],
        total_files=stats['total_files'],
        total_size_mb=total_size / (1024 ** 2),
        languages=languages,
        formats=formats,
        favorites_count=favorites_count,
        reading_count=stats.get('reading_count', 0),
        completed_count=stats.get('read_count', 0)
    )


@app.get("/api/search")
def search_books(q: str, limit: int = Query(50, ge=1, le=1000)):
    """Full-text search across books."""
    lib = get_library()
    results = lib.search(q, limit=limit)
    return [_book_to_response(book) for book in results]


# ---------------------------------------------------------------------------
# Content search helpers + endpoints
# ---------------------------------------------------------------------------

# Upper bound for content-search page size. SQLite treats a negative LIMIT
# as "no limit", so an unbounded parameter could return every segment.
_CONTENT_SEARCH_MAX_LIMIT = 500


_MARK_SPLIT = None


def _safe_snippet(snippet: str) -> str:
    """HTML-safe form of a shared-helper snippet (book-B-B24).

    :func:`book_memex.services.content_search.make_snippet` wraps matches in
    ``<mark>`` but does not escape the segment text. Split on the exact
    ``<mark>``/``</mark>`` tokens, escape everything else, and put the marks
    back, so the only markup a REST client receives is ``<mark>``. Text is
    unescaped first, so this stays correct (no ``&amp;amp;``) if the shared
    helper starts escaping on its own.
    """
    import html
    import re

    global _MARK_SPLIT
    if _MARK_SPLIT is None:
        _MARK_SPLIT = re.compile(r"(</?mark>)")
    out = []
    for part in _MARK_SPLIT.split(snippet or ""):
        if part in ("<mark>", "</mark>"):
            out.append(part)
        else:
            out.append(html.escape(html.unescape(part), quote=False))
    return "".join(out)


def _run_content_search(
    session, fts_query: str, book_id: Optional[int], limit: int,
):
    """REST content search through the shared service (one SQL for REST and MCP).

    :func:`book_memex.services.content_search.search_content` owns the SQL,
    the soft-delete predicate (live segment, file and book) and the hit
    shape; REST only makes the snippet HTML-safe.
    """
    from .services.content_search import search_content

    hits = search_content(session, fts_query, book_id=book_id, limit=limit)
    for hit in hits:
        hit["snippet"] = _safe_snippet(hit["snippet"])
    return hits


@app.get("/api/books/{book_id}/search", response_model=List[ContentSearchHit])
def within_book_search(
    book_id: int,
    q: str,
    limit: int = Query(50, ge=1, le=_CONTENT_SEARCH_MAX_LIMIT),
    advanced: bool = False,
):
    """FTS5 content search within a single book."""
    if not q or not q.strip():
        raise HTTPException(400, "q is required")
    lib = get_library()
    fts_query = safe_fts_query(q, advanced=advanced)
    if not fts_query:
        raise HTTPException(400, "q is required")
    return _run_content_search(lib.session, fts_query, book_id=book_id, limit=limit)


@app.get("/api/search/content", response_model=List[ContentSearchHit])
def cross_library_search(
    q: str,
    limit: int = Query(50, ge=1, le=_CONTENT_SEARCH_MAX_LIMIT),
    advanced: bool = False,
):
    """FTS5 content search across all books."""
    if not q or not q.strip():
        raise HTTPException(400, "q is required")
    lib = get_library()
    fts_query = safe_fts_query(q, advanced=advanced)
    if not fts_query:
        raise HTTPException(400, "q is required")
    return _run_content_search(lib.session, fts_query, book_id=None, limit=limit)


# Where each import outcome is counted in a bulk import's results (one
# table for folder, OPDS and Calibre imports).
from .calibre_import import OUTCOME_TALLY as _OUTCOME_TALLY  # noqa: E402


def _imported_book_response(lib, book) -> dict:
    """A book response plus what the import did (``import_outcome``).

    ``Library.add_book`` returns the existing book for a duplicate, so the
    outcome, not the book, says whether anything was imported: "imported",
    "added_format", "duplicate" or "archived_duplicate" (the file belongs to
    a soft-deleted book, which stays archived). The CLI prints the same.
    """
    data = _book_to_response(book)
    outcome = lib.last_import_outcome
    data["import_outcome"] = getattr(outcome, "value", outcome)
    return data


def _tally_import(results: dict, entry: dict) -> None:
    results[_OUTCOME_TALLY.get(entry.get("import_outcome"), "imported")] += 1
    results["books"].append(entry)


def _book_to_response(book) -> dict:
    """Convert Book ORM object to API response."""
    # Get primary cover if available
    cover_path = None
    if book.covers:
        primary_cover = next((c for c in book.covers if c.is_primary), book.covers[0])
        cover_path = primary_cover.path

    return {
        "id": book.id,
        "title": book.title,
        "subtitle": book.subtitle,
        "authors": [a.name for a in book.authors],
        "language": book.language,
        "publisher": book.publisher,
        "publication_date": book.publication_date,
        "series": book.series,
        "series_index": book.series_index,
        "description": book.description,
        "subjects": [s.name for s in book.subjects],
        "files": [
            {
                "format": f.format,
                "size_bytes": f.size_bytes,
                "path": f.path
            }
            for f in book.files
        ],
        "rating": book.personal.rating if book.personal else None,
        "favorite": book.personal.favorite if book.personal else False,
        "reading_status": book.personal.reading_status if book.personal else "unread",
        "tags": book.personal.personal_tags if (book.personal and book.personal.personal_tags) else [],
        "cover_path": cover_path
    }


# =========================================================================
# Views API Endpoints
# =========================================================================

@app.get("/api/views", response_model=List[ViewResponse])
def list_views():
    """List all views (builtin and user-defined)."""
    lib = get_library()
    svc = _rest_view_service(lib)
    views = svc.list(include_builtin=True)

    return [
        ViewResponse(
            name=v['name'],
            description=v.get('description'),
            builtin=v.get('builtin', False),
            count=v.get('count'),
            created_at=v.get('created_at').isoformat() if v.get('created_at') else None,
            updated_at=v.get('updated_at').isoformat() if v.get('updated_at') else None,
        )
        for v in views
    ]


@app.get("/api/views/{view_name}", response_model=ViewDetailResponse)
def get_view(view_name: str):
    """Get view details including definition."""
    from .views.dsl import is_builtin_view, get_builtin_view
    lib = get_library()
    svc = _rest_view_service(lib)

    if is_builtin_view(view_name):
        defn = get_builtin_view(view_name)
        count = svc.count(view_name)
        return ViewDetailResponse(
            name=view_name,
            description=defn.get('description'),
            builtin=True,
            definition=defn,
            count=count
        )

    view = svc.get(view_name)
    if not view:
        raise HTTPException(status_code=404, detail=f"View '{view_name}' not found")

    return ViewDetailResponse(
        name=view.name,
        description=view.description,
        builtin=False,
        definition=view.definition,
        count=view.cached_count or svc.count(view_name)
    )


@app.get("/api/views/{view_name}/books", response_model=PaginatedBooksResponse)
def get_view_books(
    view_name: str,
    limit: int = Query(50, ge=1, le=1000),
    offset: int = Query(0, ge=0)
):
    """Get books in a view with pagination (LIMIT/OFFSET run in SQL, book-B-P2)."""
    lib = get_library()
    svc = _rest_view_service(lib)

    try:
        page, total = svc.evaluate_page(view_name, limit=limit, offset=offset)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    books = [tb.book for tb in page]

    return PaginatedBooksResponse(
        items=[_book_to_response(book) for book in books],
        total=total,
        offset=offset,
        limit=limit
    )


@app.post("/api/views", response_model=ViewDetailResponse)
def create_view(request: ViewCreateRequest):
    """Create a new view."""
    lib = get_library()
    svc = _rest_view_service(lib)

    try:
        # Build filter kwargs from shorthand options
        filter_kwargs = {}
        if request.subject:
            filter_kwargs['subject'] = request.subject
        if request.author:
            filter_kwargs['author'] = request.author
        if request.favorite is not None:
            filter_kwargs['favorite'] = request.favorite
        if request.reading_status:
            filter_kwargs['reading_status'] = request.reading_status

        view = svc.create(
            name=request.name,
            definition=request.definition,
            description=request.description,
            **filter_kwargs
        )

        return ViewDetailResponse(
            name=view.name,
            description=view.description,
            builtin=False,
            definition=view.definition,
            count=svc.count(view.name)
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.patch("/api/views/{view_name}", response_model=ViewDetailResponse)
def update_view(view_name: str, request: ViewUpdateRequest):
    """Update a view."""
    from .views.dsl import is_builtin_view
    lib = get_library()
    svc = _rest_view_service(lib)

    if is_builtin_view(view_name):
        raise HTTPException(status_code=400, detail="Cannot modify builtin views")

    try:
        view = svc.update(
            name=view_name,
            definition=request.definition,
            description=request.description
        )

        return ViewDetailResponse(
            name=view.name,
            description=view.description,
            builtin=False,
            definition=view.definition,
            count=svc.count(view.name)
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.delete("/api/views/{view_name}")
def delete_view(view_name: str):
    """Delete a view."""
    from .views.dsl import is_builtin_view
    lib = get_library()
    svc = _rest_view_service(lib)

    if is_builtin_view(view_name):
        raise HTTPException(status_code=400, detail="Cannot delete builtin views")

    if svc.delete(view_name):
        return {"message": f"View '{view_name}' deleted successfully"}
    else:
        raise HTTPException(status_code=404, detail=f"View '{view_name}' not found")


@app.post("/api/views/{view_name}/books/{book_id}")
def add_book_to_view(view_name: str, book_id: int):
    """Add a book to a view."""
    from .views.dsl import is_builtin_view
    lib = get_library()
    svc = _rest_view_service(lib)

    if is_builtin_view(view_name):
        raise HTTPException(status_code=400, detail="Cannot modify builtin views")

    try:
        svc.add_book(view_name, book_id)
        return {"message": f"Book {book_id} added to view '{view_name}'"}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.delete("/api/views/{view_name}/books/{book_id}")
def remove_book_from_view(view_name: str, book_id: int):
    """Remove a book from a view."""
    from .views.dsl import is_builtin_view
    lib = get_library()
    svc = _rest_view_service(lib)

    if is_builtin_view(view_name):
        raise HTTPException(status_code=400, detail="Cannot modify builtin views")

    try:
        svc.remove_book(view_name, book_id)
        return {"message": f"Book {book_id} removed from view '{view_name}'"}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.put("/api/views/{view_name}/overrides/{book_id}")
def set_view_override(view_name: str, book_id: int, request: ViewOverrideRequest):
    """Set metadata overrides for a book within a view."""
    from .views.dsl import is_builtin_view
    lib = get_library()
    svc = _rest_view_service(lib)

    if is_builtin_view(view_name):
        raise HTTPException(status_code=400, detail="Cannot modify builtin views")

    try:
        svc.set_override(
            view_name=view_name,
            book_id=book_id,
            title=request.title,
            description=request.description,
            position=request.position
        )
        return {"message": f"Override set for book {book_id} in view '{view_name}'"}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.delete("/api/views/{view_name}/overrides/{book_id}")
def remove_view_override(view_name: str, book_id: int, field: Optional[str] = None):
    """Remove overrides for a book within a view."""
    from .views.dsl import is_builtin_view
    lib = get_library()
    svc = _rest_view_service(lib)

    if is_builtin_view(view_name):
        raise HTTPException(status_code=400, detail="Cannot modify builtin views")

    try:
        if svc.unset_override(view_name, book_id, field):
            return {"message": f"Override removed for book {book_id} in view '{view_name}'"}
        else:
            raise HTTPException(status_code=404, detail="Override not found")
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/api/views/{view_name}/yaml")
def export_view_yaml(view_name: str):
    """Export a view definition as YAML."""
    lib = get_library()
    svc = _rest_view_service(lib)

    try:
        yaml_content = svc.export_yaml(view_name)
        return JSONResponse(
            content={"yaml": yaml_content},
            media_type="application/json"
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/api/views/import")
def import_view_yaml(yaml_content: str = Form(...), overwrite: bool = Form(False)):
    """Import a view from YAML."""
    lib = get_library()
    svc = _rest_view_service(lib)

    try:
        view = svc.import_yaml(yaml_content, overwrite=overwrite)
        return ViewDetailResponse(
            name=view.name,
            description=view.description,
            builtin=False,
            definition=view.definition,
            count=svc.count(view.name)
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ---------------------------------------------------------------------------
# Marginalia endpoints
# ---------------------------------------------------------------------------

@app.post("/api/marginalia", response_model=MarginaliaOut, status_code=201)
def create_marginalia(payload: MarginaliaCreate):
    """Create a new marginalia entry."""
    lib = get_library()
    svc = MarginaliaService(lib.session, library_path=lib.library_path)
    try:
        m = svc.create(
            content=payload.content,
            highlighted_text=payload.highlighted_text,
            book_ids=payload.book_ids,
            page_number=payload.page_number,
            position=payload.position,
            category=payload.category,
            color=payload.color,
            pinned=payload.pinned,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return MarginaliaOut.from_orm(m)


@app.get("/api/marginalia", response_model=List[MarginaliaOut])
def list_marginalia(
    book_id: Optional[int] = None,
    scope: Optional[str] = None,
    include_archived: bool = False,
    limit: int = 100,
):
    """List marginalia. For now, book_id is required (cross-book listing TBD)."""
    lib = get_library()
    svc = MarginaliaService(lib.session, library_path=lib.library_path)
    if book_id is None:
        raise HTTPException(
            status_code=400,
            detail="book_id is required for now (cross-book listing not yet supported)",
        )
    rows = svc.list_for_book(
        book_id,
        scope=scope,
        include_archived=include_archived,
        limit=limit,
    )
    return [MarginaliaOut.from_orm(m) for m in rows]


@app.get("/api/marginalia/{uuid}", response_model=MarginaliaOut)
def get_marginalia(uuid: str):
    """Get a marginalia entry by uuid."""
    lib = get_library()
    svc = MarginaliaService(lib.session, library_path=lib.library_path)
    m = svc.get_by_uuid(uuid)
    if m is None:
        raise HTTPException(status_code=404, detail=f"Marginalia {uuid} not found")
    return MarginaliaOut.from_orm(m)


@app.patch("/api/marginalia/{uuid}", response_model=MarginaliaOut)
def update_marginalia(uuid: str, payload: MarginaliaUpdate):
    """Update editable fields of a marginalia entry."""
    lib = get_library()
    svc = MarginaliaService(lib.session, library_path=lib.library_path)
    m = svc.get_by_uuid(uuid)
    if m is None:
        raise HTTPException(status_code=404, detail=f"Marginalia {uuid} not found")
    if payload.content is not None:
        m.content = payload.content
    if payload.highlighted_text is not None:
        m.highlighted_text = payload.highlighted_text
    if payload.category is not None:
        m.category = payload.category
    if payload.color is not None:
        m.color = payload.color
    if payload.pinned is not None:
        m.pinned = payload.pinned
    lib.session.commit()
    return MarginaliaOut.from_orm(m)


@app.delete("/api/marginalia/{uuid}", status_code=204)
def delete_marginalia(uuid: str, hard: bool = False):
    """Soft-delete (default) or hard-delete a marginalia entry."""
    lib = get_library()
    svc = MarginaliaService(lib.session, library_path=lib.library_path)
    m = svc.get_by_uuid(uuid)
    if m is None:
        raise HTTPException(status_code=404, detail=f"Marginalia {uuid} not found")
    if hard:
        svc.hard_delete(m)
    else:
        svc.archive(m)
    return None


@app.post("/api/marginalia/{uuid}/restore", response_model=MarginaliaOut)
def restore_marginalia(uuid: str):
    """Restore a soft-deleted marginalia entry."""
    lib = get_library()
    svc = MarginaliaService(lib.session, library_path=lib.library_path)
    m = svc.get_by_uuid(uuid)
    if m is None:
        raise HTTPException(status_code=404, detail=f"Marginalia {uuid} not found")
    svc.restore(m)
    return MarginaliaOut.from_orm(m)


# ---------------------------------------------------------------------------
# Reading-session endpoints
# ---------------------------------------------------------------------------

@app.post("/api/reading/sessions/start", response_model=ReadingSessionOut, status_code=201)
def start_reading_session(payload: StartSessionIn):
    """Begin a new reading session."""
    lib = get_library()
    svc = ReadingSessionService(lib.session)
    try:
        rs = svc.start(book_id=payload.book_id, start_anchor=payload.start_anchor)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return ReadingSessionOut.from_orm(rs)


@app.post("/api/reading/sessions/{uuid}/end", response_model=ReadingSessionOut)
def end_reading_session(uuid: str, payload: EndSessionIn):
    """Close a reading session (idempotent once ended)."""
    lib = get_library()
    svc = ReadingSessionService(lib.session)
    try:
        rs = svc.end(uuid, end_anchor=payload.end_anchor)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return ReadingSessionOut.from_orm(rs)


@app.get("/api/reading/sessions", response_model=List[ReadingSessionOut])
def list_reading_sessions(
    book_id: int,
    include_archived: bool = False,
    limit: int = 50,
):
    """List reading sessions for a book, newest first."""
    lib = get_library()
    svc = ReadingSessionService(lib.session)
    rows = svc.list_for_book(book_id, include_archived=include_archived, limit=limit)
    return [ReadingSessionOut.from_orm(r) for r in rows]


@app.delete("/api/reading/sessions/{uuid}", status_code=204)
def delete_reading_session(uuid: str, hard: bool = False):
    """Soft-delete (default) or hard-delete a reading session."""
    lib = get_library()
    svc = ReadingSessionService(lib.session)
    rs = svc.get_by_uuid(uuid)
    if rs is None:
        raise HTTPException(status_code=404, detail=f"ReadingSession {uuid} not found")
    if hard:
        svc.hard_delete(rs)
    else:
        svc.archive(rs)
    return None


@app.post("/api/reading/sessions/{uuid}/restore", response_model=ReadingSessionOut)
def restore_reading_session(uuid: str):
    """Restore a soft-deleted reading session."""
    lib = get_library()
    svc = ReadingSessionService(lib.session)
    rs = svc.get_by_uuid(uuid)
    if rs is None:
        raise HTTPException(status_code=404, detail=f"ReadingSession {uuid} not found")
    svc.restore(rs)
    return ReadingSessionOut.from_orm(rs)


# ---------------------------------------------------------------------------
# Reading-progress endpoints
# ---------------------------------------------------------------------------

def _get_or_create_personal(session, book_id: int) -> PersonalMetadata:
    """Fetch the PersonalMetadata row for ``book_id`` or create a blank one."""
    pm = session.query(PersonalMetadata).filter_by(book_id=book_id).first()
    if pm is None:
        pm = PersonalMetadata(book_id=book_id)
        session.add(pm)
        session.flush()
    return pm


@app.get("/api/reading/progress", response_model=ProgressOut)
def get_reading_progress(book_id: int):
    """Return current reading progress for a book. Defaults to nulls if no row exists."""
    lib = get_library()
    pm = lib.session.query(PersonalMetadata).filter_by(book_id=book_id).first()
    if pm is None:
        return ProgressOut(book_id=book_id, anchor=None, percentage=None, updated_at=None)
    return ProgressOut(
        book_id=book_id,
        anchor=pm.progress_anchor,
        percentage=float(pm.reading_progress) if pm.reading_progress is not None else None,
        updated_at=None,  # progress has no dedicated timestamp column yet; don't misreport date_added
    )


@app.post("/api/reading/progress", response_model=ProgressOut)
def post_reading_progress(payload: ProgressIn):
    """Auto-sync endpoint: accept only if new percentage is at or after current."""
    lib = get_library()
    pm = _get_or_create_personal(lib.session, payload.book_id)
    current_pct = pm.reading_progress or 0
    if payload.percentage is not None and payload.percentage < current_pct:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Progress would go backwards: current={current_pct}, "
                f"new={payload.percentage}. Use PATCH to force-set."
            ),
        )
    pm.progress_anchor = payload.anchor
    if payload.percentage is not None:
        pm.reading_progress = int(round(payload.percentage))
    lib.session.commit()
    return ProgressOut(
        book_id=payload.book_id,
        anchor=pm.progress_anchor,
        percentage=float(pm.reading_progress) if pm.reading_progress is not None else None,
        updated_at=None,
    )


@app.patch("/api/reading/progress", response_model=ProgressOut)
def patch_reading_progress(payload: ProgressIn):
    """Explicit-set endpoint: always wins, bypasses the forward-only check."""
    lib = get_library()
    pm = _get_or_create_personal(lib.session, payload.book_id)
    pm.progress_anchor = payload.anchor
    if payload.percentage is not None:
        pm.reading_progress = int(round(payload.percentage))
    lib.session.commit()
    return ProgressOut(
        book_id=payload.book_id,
        anchor=pm.progress_anchor,
        percentage=float(pm.reading_progress) if pm.reading_progress is not None else None,
        updated_at=None,
    )


def get_web_interface() -> str:
    """The management web UI page, ``server/templates/index.html``.

    Its script and styles are static files, ``/static/app.js`` and
    ``/static/app.css`` (from ``server/static/``), and the page has no inline
    script, event handler or style attribute, so :data:`SPA_CSP` can forbid
    all inline code. Until Wave 2 this was a 2,400-line string in this module.
    """
    return (_SERVER_DIR / "templates" / "index.html").read_text(encoding="utf-8")
