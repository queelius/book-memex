"""
Database-backed Library class for book-memex.

Provides a fluent API for managing ebook libraries using SQLAlchemy + SQLite.
"""

from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple
from datetime import datetime
import logging

from sqlalchemy import exists, func, literal_column, or_, and_, select, table, text, update
from sqlalchemy.orm import Query, Session

from .db.models import Book, Author, Subject, File, PersonalMetadata
from .core.soft_delete import filter_active
from .db.session import open_database, set_current, release_current
from .search_parser import SearchSyntaxError, compile_search_query  # noqa: F401 (re-export)

logger = logging.getLogger(__name__)


def _has_personal_tag(name: str):
    """SQL predicate: ``personal_metadata.personal_tags`` (a JSON array)
    contains exactly ``name``."""
    tags = func.json_each(PersonalMetadata.personal_tags).table_valued("value")
    return exists(select(literal_column("1")).select_from(tags).where(tags.c.value == name))


class Library:
    """
    Database-backed library for managing ebooks.

    Usage:
        lib = Library.open("/path/to/library")
        lib.add_book(Path("book.pdf"), {"title": "My Book", "creators": ["Author"]})
        results = lib.search("python programming")
        stats = lib.stats()
        lib.close()
    """

    def __init__(self, library_path: Path, session: Session, database=None):
        self.library_path = Path(library_path)
        self.session = session
        # This library's own engine and session registry (book-A-B13);
        # None when a session was handed in directly.
        self._database = database
        self._import_service = None
        self._text_service = None

    @property
    def import_service(self):
        """The import service, built on first use.

        Building it lazily keeps PyMuPDF, pypdf, ebooklib and Pillow out of
        processes that never import a file (the MCP server, queries), and
        keeps ``files/`` and ``covers/`` from being created by a read-only
        open (audit book-A-P2, P9).
        """
        if self._import_service is None:
            from .services.import_service import ImportService
            self._import_service = ImportService(self.library_path, self.session)
        return self._import_service

    @import_service.setter
    def import_service(self, value):
        self._import_service = value

    @property
    def text_service(self):
        """The full-text extraction service, built on first use."""
        if self._text_service is None:
            from .services.text_extraction import TextExtractionService
            self._text_service = TextExtractionService(self.library_path)
        return self._text_service

    @text_service.setter
    def text_service(self, value):
        self._text_service = value

    @property
    def last_import_outcome(self):
        """What this thread's last add_book call did (an ImportOutcome; see
        ImportService.import_file): a new book, an added format, a
        duplicate, or a file of a soft-deleted book."""
        return self.import_service.last_outcome

    @property
    def db_path(self) -> Path:
        """Path to the SQLite database file."""
        return self.library_path / "library.db"

    @classmethod
    def open(cls, library_path: Path, echo: bool = False) -> 'Library':
        """
        Open or create a library.

        Args:
            library_path: Path to library directory
            echo: If True, log all SQL statements

        Returns:
            Library instance
        """
        # "~/books" must not become a literal ./~ directory (book-B-B26).
        library_path = Path(library_path).expanduser()
        # Each Library has its own engine and session registry; closing one
        # library no longer disposes another's (book-A-B13). It also becomes
        # the "current" database for the module-level helpers in db.session.
        database = open_database(library_path, echo=echo)
        set_current(database)
        # Hold the thread-local registry proxy rather than a single resolved
        # Session (see R3): when this Library is shared across request threads
        # (the FastAPI server keeps one global instance), every thread resolves
        # to its own Session through the proxy, so concurrent requests cannot
        # tear each other's uncommitted writes.
        session = database.registry

        # A library whose segments are still in the legacy text_chunks table
        # needs `lib repair-content` (book-A-B2); opening never runs it.
        from .services.content_repair import warn_if_repair_needed
        warning = warn_if_repair_needed(session)
        if warning:
            logger.warning("%s: %s", library_path, warning)
        session.rollback()  # end the read transaction the check opened

        logger.debug(f"Opened library at {library_path}")
        return cls(library_path, session, database)

    def close(self):
        """Close this library's sessions and database connections.

        Only this library's engine is disposed; another open Library keeps
        working (book-A-B13). Uncommitted changes are discarded.
        """
        if self.session:
            self.session.close()
        if self._database is not None:
            release_current(self._database)
            self._database.dispose()
        logger.debug("Closed library")

    def export_html_app(self, out_path: Path) -> Dict[str, Any]:
        """Export the library as a self-contained single-file HTML SPA.

        The file includes vendored sql.js (no CDN), a gzipped+base64
        copy of a denormalized export DB, hash routing, and warm-palette
        styling matching the rest of the *-memex ecosystem.

        See :mod:`book_memex.exports.html_app` for full details.
        """
        from .exports.html_app import export_html_app as _do_export
        return _do_export(self, Path(out_path))

    def import_arkiv(self, path: Path, *, merge: bool = False) -> Dict[str, int]:
        """Import an arkiv bundle into the library.

        Accepts directory, .zip, .tar.gz/.tgz, bare .jsonl, or .jsonl.gz.
        Insert-or-skip semantics by unique_id (book) and uuid (marginalia,
        reading session). See
        :mod:`book_memex.services.arkiv_import` for full details.
        """
        from .services.arkiv_import import import_arkiv as _do_import
        return _do_import(self, Path(path), merge=merge)

    def export_arkiv(self, out_path: Path) -> Dict[str, Any]:
        """
        Export the library as an arkiv bundle (records.jsonl + schema.yaml).

        The arkiv format emits one JSONL record per non-archived Book,
        Marginalia, and ReadingSession. Each record has a ``kind`` and
        a book-memex URI. See :mod:`book_memex.exports.arkiv` for the
        record schema.

        Args:
            out_path: Output directory (created if missing).

        Returns:
            Summary dict with file paths and per-kind counts.
        """
        from .exports.arkiv import export_arkiv as _do_export
        return _do_export(self, Path(out_path))

    def add_book(self, file_path: Path, metadata: Dict[str, Any],
                 extract_text: bool = True, extract_cover: bool = True) -> Optional[Book]:
        """
        Add a book to the library.

        Args:
            file_path: Path to ebook file
            metadata: Metadata dictionary (title, creators, subjects, etc.)
            extract_text: Whether to extract full text
            extract_cover: Whether to extract cover image

        Returns:
            Book instance or None if import failed. ``last_import_outcome``
            then says whether the book is new, a duplicate, or an archived
            (soft-deleted) duplicate.
        """
        book = self.import_service.import_file(
            file_path,
            metadata,
            extract_text=extract_text,
            extract_cover=extract_cover
        )

        if book:
            # When text extraction is skipped, no books_fts row is created
            # (the FTS writer runs only during extraction), so the book would
            # be invisible to Library.search. Insert a metadata-only FTS row
            # so it is at least searchable by title/description (BM-5).
            if not extract_text:
                from .services.text_extraction import reindex_book_metadata
                reindex_book_metadata(self.session, book.id)
                self.session.commit()
            logger.debug(f"Added book: {book.title}")

        return book

    def add_calibre_book(self, metadata_opf_path: Path) -> Optional[Book]:
        """
        Add book from Calibre metadata.opf file.

        Args:
            metadata_opf_path: Path to metadata.opf

        Returns:
            Book instance or None
        """
        return self.import_service.import_calibre_book(metadata_opf_path)

    def batch_import(self, files_and_metadata: List[Tuple[Path, Dict[str, Any]]],
                    show_progress: bool = True) -> List[Book]:
        """
        Import multiple books with progress tracking.

        Args:
            files_and_metadata: List of (file_path, metadata) tuples
            show_progress: Whether to show progress bar

        Returns:
            List of imported Book instances
        """
        file_paths = [f for f, _ in files_and_metadata]
        metadata_list = [m for _, m in files_and_metadata]

        return self.import_service.batch_import(
            file_paths,
            metadata_list,
            show_progress=show_progress
        )

    def get_book(self, book_id: int, *, include_archived: bool = False) -> Optional[Book]:
        """Get book by ID. Soft-deleted books are hidden unless requested."""
        book = self.session.get(Book, book_id)
        if book is not None and book.archived_at is not None and not include_archived:
            return None
        return book

    def get_book_by_unique_id(
        self, unique_id: str, *, include_archived: bool = False
    ) -> Optional[Book]:
        """Get book by unique ID. Soft-deleted books are hidden unless requested."""
        q = filter_active(
            self.session.query(Book).filter_by(unique_id=unique_id),
            Book,
            include_archived=include_archived,
        )
        return q.first()

    def query(self) -> 'QueryBuilder':
        """Start a fluent query."""
        return QueryBuilder(self.session)

    def _ranked_search_query(self, fts_query: Optional[str] = None) -> Query:
        """Build a live-book query, joining FTS before any result bounds.

        The FTS side is grouped by book (best rank), so a book with two
        ``books_fts`` rows (an old library before ``lib migrate`` dedupes
        them) is one result, and pages neither repeat nor skip books."""
        books = self.session.query(Book).filter(Book.archived_at.is_(None))
        if fts_query:
            hits = (
                select(
                    literal_column("book_id").label("book_id"),
                    func.min(literal_column("rank")).label("rank"),
                )
                .select_from(table("books_fts"))
                .where(literal_column("books_fts").match(fts_query))
                .group_by(literal_column("book_id"))
                .subquery("fts_hits")
            )
            books = books.join(hits, Book.id == hits.c.book_id).order_by(hits.c.rank)
        return books.order_by(Book.id)

    def search(self, query: str, limit: int = 50, offset: int = 0) -> List[Book]:
        """
        Advanced search across books with field-specific queries and boolean logic.

        Supports:
            - Field searches: title:Python, author:Knuth, tag:programming
            - Phrases: "machine learning", title:"deep learning"
            - Boolean: AND (implicit), OR (explicit), NOT/-prefix (negation),
              parentheses for grouping
            - Comparisons: rating:>=4, rating:3-5
            - Filters: language:en, format:pdf, favorite:true

        Examples:
            title:Python rating:>=4 format:pdf
            author:"Donald Knuth" series:TAOCP
            tag:programming favorite:true NOT java

        Every term is searched as text (punctuation included: C++,
        self-help); a negated term excludes books, so ``-java`` alone lists
        the books without it. See :mod:`book_memex.search_parser`.

        Args:
            query: Search query (supports advanced syntax or plain text)
            limit: Maximum number of results
            offset: Number of results to skip (for pagination)

        Returns:
            List of matching books

        Raises:
            SearchSyntaxError: (a ValueError) for an unknown ``field:``.
                There is no fallback that retries the raw string: it failed
                the same way and turned every error into "no results"
                (audit book-A-B8).
        """
        parsed, where_clause, params = compile_search_query(query)
        if not parsed.has_fts_terms() and not where_clause:
            return []

        # One query, so metadata and lifecycle filters run before the result
        # bounds. No overfetch factor can guarantee complete filtered pages,
        # and ghost FTS rows must not consume slots.
        books_query = self._ranked_search_query(parsed.fts_query)
        if where_clause:
            books_query = books_query.filter(text(where_clause).bindparams(**params))
        return books_query.offset(offset).limit(limit).all()

    def stats(self) -> Dict[str, Any]:
        """
        Get library statistics.

        Counts cover live books only: soft-deleted books, their files and
        their personal metadata are left out, as are files archived on
        their own. Authors and subjects are those of live books.

        Returns:
            Dictionary with statistics
        """
        from .db.models import book_authors, book_subjects

        live = Book.archived_at.is_(None)
        live_file = and_(File.archived_at.is_(None), live)

        total_books = self.session.query(func.count(Book.id)).filter(live).scalar()
        total_authors = (
            self.session.query(func.count(func.distinct(book_authors.c.author_id)))
            .join(Book, Book.id == book_authors.c.book_id)
            .filter(live)
            .scalar()
        )
        total_subjects = (
            self.session.query(func.count(func.distinct(book_subjects.c.subject_id)))
            .join(Book, Book.id == book_subjects.c.book_id)
            .filter(live)
            .scalar()
        )
        total_files = (
            self.session.query(func.count(File.id))
            .join(Book, Book.id == File.book_id)
            .filter(live_file)
            .scalar()
        )

        # Reading stats
        def _status_count(status: str) -> int:
            return (
                self.session.query(func.count(PersonalMetadata.id))
                .join(Book, Book.id == PersonalMetadata.book_id)
                .filter(live, PersonalMetadata.reading_status == status)
                .scalar()
            )

        read_count = _status_count('read')
        reading_count = _status_count('reading')

        # Language distribution
        lang_dist = self.session.query(
            Book.language,
            func.count(Book.id)
        ).filter(live).group_by(Book.language).all()

        # Format distribution
        format_dist = (
            self.session.query(File.format, func.count(File.id))
            .join(Book, Book.id == File.book_id)
            .filter(live_file)
            .group_by(File.format)
            .all()
        )

        return {
            'total_books': total_books,
            'total_authors': total_authors,
            'total_subjects': total_subjects,
            'total_files': total_files,
            'read_count': read_count,
            'reading_count': reading_count,
            'languages': dict(lang_dist),
            'formats': dict(format_dist)
        }

    def get_all_books(
        self, limit: Optional[int] = None, offset: int = 0,
        *, include_archived: bool = False,
    ) -> List[Book]:
        """
        Get all books with optional pagination.

        Args:
            limit: Maximum number of books
            offset: Starting offset
            include_archived: Include soft-deleted books (default False).

        Returns:
            List of books
        """
        query = filter_active(
            self.session.query(Book), Book, include_archived=include_archived
        ).order_by(Book.title)

        if limit:
            query = query.limit(limit).offset(offset)

        return query.all()

    def get_books_by_author(
        self, author_name: str, *, include_archived: bool = False
    ) -> List[Book]:
        """Get all books by an author."""
        return filter_active(
            self.session.query(Book).join(Book.authors).filter(
                Author.name.ilike(f"%{author_name}%")
            ),
            Book, include_archived=include_archived,
        ).all()

    def get_books_by_subject(
        self, subject_name: str, *, include_archived: bool = False
    ) -> List[Book]:
        """Get all books with a subject."""
        return filter_active(
            self.session.query(Book).join(Book.subjects).filter(
                Subject.name.ilike(f"%{subject_name}%")
            ),
            Book, include_archived=include_archived,
        ).all()

    def update_reading_status(self, book_id: int, status: str,
                             progress: Optional[int] = None,
                             rating: Optional[int] = None):
        """
        Update reading status for a book.

        Args:
            book_id: Book ID
            status: Reading status (unread, reading, read)
            progress: Reading progress percentage (0-100)
            rating: Rating (1-5)
        """
        personal = self.session.query(PersonalMetadata).filter_by(
            book_id=book_id
        ).first()

        if personal:
            personal.reading_status = status
            if progress is not None:
                personal.reading_progress = progress
            if rating is not None:
                personal.rating = rating

            if status == 'read':
                personal.date_finished = datetime.now()

            self.session.commit()
            logger.debug(f"Updated reading status for book {book_id}: {status}")

    def set_favorite(self, book_id: int, favorite: bool = True):
        """
        Mark/unmark book as favorite.

        Args:
            book_id: Book ID
            favorite: True to mark as favorite, False to unmark
        """


        personal = self.session.query(PersonalMetadata).filter_by(
            book_id=book_id
        ).first()

        if not personal:
            # Create personal metadata if it doesn't exist
            personal = PersonalMetadata(book_id=book_id, favorite=favorite)
            self.session.add(personal)
        else:
            personal.favorite = favorite

        self.session.commit()
        logger.debug(f"Set favorite for book {book_id}: {favorite}")

    # Reading Queue Methods

    def get_reading_queue(self) -> List[Book]:
        """
        Get all books in the reading queue, ordered by position.

        Soft-deleted books keep their queue position (so a restore puts
        them back) but are not listed.

        Returns:
            List of books in queue order
        """
        return self.session.query(Book).join(Book.personal).filter(
            PersonalMetadata.queue_position.isnot(None),
            Book.archived_at.is_(None),
        ).order_by(PersonalMetadata.queue_position).all()

    def add_to_queue(self, book_id: int, position: Optional[int] = None):
        """
        Add a book to the reading queue.

        Args:
            book_id: Book ID to add
            position: Position in queue (1-based). If None, adds to end.
        """


        personal = self.session.query(PersonalMetadata).filter_by(
            book_id=book_id
        ).first()

        if not personal:
            personal = PersonalMetadata(book_id=book_id)
            self.session.add(personal)
            self.session.flush()

        # Get current max position
        max_pos = self.session.query(func.max(PersonalMetadata.queue_position)).scalar() or 0

        if position is None:
            # Add to end
            personal.queue_position = max_pos + 1
        else:
            # Insert at specific position, shift others down
            position = max(1, position)  # Ensure positive
            self.session.query(PersonalMetadata).filter(
                PersonalMetadata.queue_position >= position,
                PersonalMetadata.queue_position.isnot(None)
            ).update({PersonalMetadata.queue_position: PersonalMetadata.queue_position + 1})
            personal.queue_position = position

        self.session.commit()
        logger.debug(f"Added book {book_id} to queue at position {personal.queue_position}")

    def remove_from_queue(self, book_id: int):
        """
        Remove a book from the reading queue.

        Args:
            book_id: Book ID to remove
        """


        personal = self.session.query(PersonalMetadata).filter_by(
            book_id=book_id
        ).first()

        if personal and personal.queue_position is not None:
            old_position = personal.queue_position
            personal.queue_position = None

            # Shift other items up to fill gap
            self.session.query(PersonalMetadata).filter(
                PersonalMetadata.queue_position > old_position
            ).update({PersonalMetadata.queue_position: PersonalMetadata.queue_position - 1})

            self.session.commit()
            logger.debug(f"Removed book {book_id} from queue")

    def reorder_queue(self, book_id: int, new_position: int):
        """
        Move a book to a new position in the queue.

        Args:
            book_id: Book ID to move
            new_position: New position (1-based)
        """


        personal = self.session.query(PersonalMetadata).filter_by(
            book_id=book_id
        ).first()

        if not personal or personal.queue_position is None:
            # Not in queue, add it
            self.add_to_queue(book_id, new_position)
            return

        old_position = personal.queue_position
        new_position = max(1, new_position)

        if old_position == new_position:
            return  # No change needed

        if old_position < new_position:
            # Moving down: shift items between old and new up
            self.session.query(PersonalMetadata).filter(
                PersonalMetadata.queue_position > old_position,
                PersonalMetadata.queue_position <= new_position,
                PersonalMetadata.queue_position.isnot(None)
            ).update({PersonalMetadata.queue_position: PersonalMetadata.queue_position - 1})
        else:
            # Moving up: shift items between new and old down
            self.session.query(PersonalMetadata).filter(
                PersonalMetadata.queue_position >= new_position,
                PersonalMetadata.queue_position < old_position,
                PersonalMetadata.queue_position.isnot(None)
            ).update({PersonalMetadata.queue_position: PersonalMetadata.queue_position + 1})

        personal.queue_position = new_position
        self.session.commit()
        logger.debug(f"Moved book {book_id} from position {old_position} to {new_position}")

    def clear_queue(self):
        """Clear all books from the reading queue."""


        self.session.query(PersonalMetadata).filter(
            PersonalMetadata.queue_position.isnot(None)
        ).update({PersonalMetadata.queue_position: None})
        self.session.commit()
        logger.debug("Cleared reading queue")

    def add_tags(self, book_id: int, tags: List[str]):
        """
        Add personal tags to a book.

        Args:
            book_id: Book ID
            tags: List of tag strings
        """


        personal = self.session.query(PersonalMetadata).filter_by(
            book_id=book_id
        ).first()

        if not personal:
            personal = PersonalMetadata(book_id=book_id, personal_tags=tags)
            self.session.add(personal)
        else:
            existing_tags = personal.personal_tags or []
            # Add new tags without duplicates
            combined = list(set(existing_tags + tags))
            personal.personal_tags = combined

        self.session.commit()
        logger.debug(f"Added tags to book {book_id}: {tags}")

    def remove_tags(self, book_id: int, tags: List[str]):
        """
        Remove personal tags from a book.

        Args:
            book_id: Book ID
            tags: List of tag strings to remove
        """


        personal = self.session.query(PersonalMetadata).filter_by(
            book_id=book_id
        ).first()

        if personal and personal.personal_tags:
            personal.personal_tags = [t for t in personal.personal_tags if t not in tags]
            self.session.commit()
            logger.debug(f"Removed tags from book {book_id}: {tags}")

    def add_subject(self, book_id: int, subject_name: str):
        """
        Add a subject/tag to a book.

        Args:
            book_id: Book ID
            subject_name: Subject/tag name to add
        """
        book = self.session.query(Book).filter_by(id=book_id).first()
        if not book:
            logger.warning(f"Book {book_id} not found")
            return

        # Check if subject already exists
        subject = self.session.query(Subject).filter_by(name=subject_name).first()
        if not subject:
            subject = Subject(name=subject_name)
            self.session.add(subject)

        # Add subject to book if not already present
        if subject not in book.subjects:
            book.subjects.append(subject)
            self.session.commit()
            logger.debug(f"Added subject '{subject_name}' to book {book_id}")

    def add_marginalia(
        self,
        book_ids: Optional[List[int]] = None,
        content: Optional[str] = None,
        highlighted_text: Optional[str] = None,
        page_number: Optional[int] = None,
        category: Optional[str] = None,
    ) -> int:
        """Add a marginalia entry, optionally linked to one or more books.

        Returns:
            Marginalia ID
        """
        from .services.marginalia_service import MarginaliaService
        service = MarginaliaService(self.session, self.library_path)
        entry = service.create(
            content=content,
            highlighted_text=highlighted_text,
            book_ids=book_ids,
            page_number=page_number,
            category=category,
        )
        return entry.id

    def get_marginalia(self, book_id: int) -> List:
        """Get all marginalia for a book."""
        from .services.marginalia_service import MarginaliaService
        service = MarginaliaService(self.session)
        return service.list_for_book(book_id)

    def delete_marginalia(self, marginalia_id: int):
        """Delete a marginalia entry."""
        from .services.marginalia_service import MarginaliaService
        service = MarginaliaService(self.session)
        service.delete(marginalia_id)

    # -------------------------------------------------------------------------
    # Review Methods
    # -------------------------------------------------------------------------

    def add_review(self, book_id: int, content: str,
                   title: Optional[str] = None,
                   rating: Optional[float] = None,
                   review_type: str = 'personal',
                   visibility: str = 'private') -> int:
        """
        Add a review to a book.

        Args:
            book_id: Book ID
            content: Review text (markdown supported)
            title: Review headline/title (optional)
            rating: Rating 1-5 stars (optional, separate from book rating)
            review_type: Type of review (personal, summary, critique, notes)
            visibility: Visibility level (private, public)

        Returns:
            Review ID
        """
        from .db.models import Review

        review = Review(
            book_id=book_id,
            content=content,
            title=title,
            rating=rating,
            review_type=review_type,
            visibility=visibility
        )
        self.session.add(review)
        self.session.commit()

        logger.debug(f"Added review to book {book_id}")
        return review.id

    def get_reviews(self, book_id: int) -> List:
        """
        Get all reviews for a book.

        Args:
            book_id: Book ID

        Returns:
            List of Review objects
        """
        from .db.models import Review

        return self.session.query(Review).filter_by(
            book_id=book_id
        ).order_by(Review.created_at.desc()).all()

    def get_review(self, review_id: int):
        """
        Get a specific review by ID.

        Args:
            review_id: Review ID

        Returns:
            Review object or None
        """
        from .db.models import Review
        return self.session.get(Review, review_id)

    def update_review(self, review_id: int,
                      content: Optional[str] = None,
                      title: Optional[str] = None,
                      rating: Optional[float] = None,
                      review_type: Optional[str] = None,
                      visibility: Optional[str] = None) -> bool:
        """
        Update an existing review.

        Args:
            review_id: Review ID
            content: New review text
            title: New title
            rating: New rating
            review_type: New review type
            visibility: New visibility

        Returns:
            True if updated, False if not found
        """
        from .db.models import Review

        review = self.session.get(Review, review_id)
        if not review:
            return False

        if content is not None:
            review.content = content
        if title is not None:
            review.title = title
        if rating is not None:
            review.rating = rating
        if review_type is not None:
            review.review_type = review_type
        if visibility is not None:
            review.visibility = visibility

        self.session.commit()
        logger.debug(f"Updated review {review_id}")
        return True

    def delete_review(self, review_id: int) -> bool:
        """
        Delete a review.

        Args:
            review_id: Review ID

        Returns:
            True if deleted, False if not found
        """
        from .db.models import Review

        review = self.session.get(Review, review_id)
        if review:
            self.session.delete(review)
            self.session.commit()
            logger.debug(f"Deleted review {review_id}")
            return True
        return False

    def add_to_virtual_library(self, book_id: int, library_name: str):
        """
        Add a book to a virtual library (collection/view).

        Args:
            book_id: Book ID
            library_name: Name of the virtual library
        """


        personal = self.session.query(PersonalMetadata).filter_by(
            book_id=book_id
        ).first()

        if not personal:
            # Use personal_tags as virtual_libraries array
            personal = PersonalMetadata(book_id=book_id, personal_tags=[library_name])
            self.session.add(personal)
        else:
            existing_libs = personal.personal_tags or []
            if library_name not in existing_libs:
                # Assign a new list: appending to the loaded list in place is
                # invisible to the (non-mutable) JSON column, so a book's
                # second virtual library was silently never saved.
                personal.personal_tags = [*existing_libs, library_name]

        self.session.commit()
        logger.debug(f"Added book {book_id} to virtual library '{library_name}'")

    def remove_from_virtual_library(self, book_id: int, library_name: str):
        """
        Remove a book from a virtual library.

        Args:
            book_id: Book ID
            library_name: Name of the virtual library
        """


        personal = self.session.query(PersonalMetadata).filter_by(
            book_id=book_id
        ).first()

        if personal and personal.personal_tags:
            personal.personal_tags = [lib for lib in personal.personal_tags if lib != library_name]
            self.session.commit()
            logger.debug(f"Removed book {book_id} from virtual library '{library_name}'")

    def get_virtual_library(self, library_name: str) -> List[Book]:
        """
        Get all (live) books in a virtual library.

        Membership is an exact element match in the ``personal_tags`` JSON
        array (``json_each``). The old ``.contains`` was a LIKE on the JSON
        text, so library "ai" also matched a book tagged "brain" (audit
        2026-12-17, book-A-B21).

        Args:
            library_name: Name of the virtual library

        Returns:
            List of books in this virtual library
        """
        return (
            self.session.query(Book)
            .join(Book.personal)
            .filter(_has_personal_tag(library_name), Book.archived_at.is_(None))
            .all()
        )

    def list_virtual_libraries(self) -> List[str]:
        """
        Get all unique virtual library names.

        Returns:
            List of virtual library names
        """


        # Get all personal_tags arrays of live books and flatten them
        all_metadata = self.session.query(PersonalMetadata).join(
            Book, Book.id == PersonalMetadata.book_id
        ).filter(
            PersonalMetadata.personal_tags.isnot(None),
            Book.archived_at.is_(None),
        ).all()

        libraries = set()
        for pm in all_metadata:
            if pm.personal_tags:
                libraries.update(pm.personal_tags)

        return sorted(list(libraries))

    def delete_book(self, book_id: int, hard: bool = False, delete_files: bool = False):
        """
        Delete a book from the library.

        Soft delete by default (set ``archived_at``), per workspace
        convention C1: the book is hidden from default queries but its
        reading sessions, personal metadata, identifiers, and marginalia
        links survive, and its ``book-memex://book/<id>`` URI keeps
        resolving until an explicit purge. ``hard=True`` physically deletes
        the row (cascading away those children). ``delete_files`` only
        unlinks files when ``hard=True`` (a soft delete leaves files in
        place so a restore is lossless).

        Args:
            book_id: Book ID
            hard: If True, physically delete the row and cascade children.
            delete_files: If True (only honored with hard=True), also
                delete physical files.
        """
        # include_archived so a hard purge of an already-soft-deleted book
        # still finds it.
        book = self.get_book(book_id, include_archived=True)
        if not book:
            logger.warning(f"Book {book_id} not found")
            return

        from .services.book_lifecycle import archive_book, hard_delete_book

        if not hard:
            archive_book(self.session, book)
            logger.debug(f"Archived book: {book.title}")
            return

        title = book.title
        # Files only with hard=True; tombstones (C16) for the book and the
        # reading sessions the cascade takes; the books_fts row is dropped.
        hard_delete_book(
            self.session, book,
            library_path=self.library_path, delete_files=delete_files,
        )
        logger.debug(f"Hard-deleted book: {title}")

    def restore_book(self, book_id: int) -> bool:
        """Restore a soft-deleted book (clear ``archived_at``).

        Returns False when no book has that id. Restoring a live book is a
        no-op that returns True. The book's files, notes, sessions and
        personal metadata were kept by the soft delete, so nothing else
        changes.
        """
        from .services.book_lifecycle import restore_book

        book = self.get_book(book_id, include_archived=True)
        if book is None:
            return False
        restore_book(self.session, book)
        return True

    def merge_books(
        self,
        primary_id: int,
        secondary_ids: List[int],
        delete_secondary_files: bool = False,
    ) -> Tuple[Optional[Book], List[int]]:
        """
        Merge multiple books into one, combining metadata and files.

        The primary book absorbs metadata and files from secondary books.
        Secondary books are deleted after merging.

        Merge strategy:
        - Scalar fields: Keep primary's value, fallback to secondary if empty
        - Relationships (authors, subjects, tags): Union of all
        - Files/covers: Move all to primary
        - Reviews and view overrides: Move to primary (a view override the
          primary already has in that view wins; it gains fields only the
          secondary had set)
        - Personal metadata: Keep higher rating, combine dates

        Args:
            primary_id: ID of the book to keep (receives merged data)
            secondary_ids: IDs of books to merge into primary (will be deleted)
            delete_secondary_files: If True, delete physical files from secondaries
                                   that duplicate primary's files (by hash)

        Returns:
            Tuple of (merged book, list of deleted book IDs)

        Example:
            >>> merged, deleted = lib.merge_books(42, [43, 44])
            >>> print(f"Merged {len(deleted)} books into {merged.title}")
        """
        from .db.models import (
            Book, Author, Subject, Tag, File, Cover, Contributor,
            Identifier, PersonalMetadata, BookConcept, ReadingSession,
            utc_now
        )

        # Get primary book
        primary = self.get_book(primary_id)
        if not primary:
            logger.error(f"Primary book {primary_id} not found")
            return None, []

        # Get secondary books
        secondaries = []
        for sid in secondary_ids:
            if sid == primary_id:
                continue  # Skip if same as primary
            book = self.get_book(sid)
            if book:
                secondaries.append(book)
            else:
                logger.warning(f"Secondary book {sid} not found, skipping")

        if not secondaries:
            logger.warning("No valid secondary books to merge")
            return primary, []

        deleted_ids = []

        # Track existing file hashes to detect duplicates
        primary_hashes = {f.file_hash for f in primary.files}

        for secondary in secondaries:
            logger.debug(f"Merging '{secondary.title}' into '{primary.title}'")

            # === Merge scalar fields (prefer non-empty) ===
            if not primary.subtitle and secondary.subtitle:
                primary.subtitle = secondary.subtitle
            if not primary.sort_title and secondary.sort_title:
                primary.sort_title = secondary.sort_title
            if not primary.language and secondary.language:
                primary.language = secondary.language
            if not primary.publisher and secondary.publisher:
                primary.publisher = secondary.publisher
            if not primary.publication_date and secondary.publication_date:
                primary.publication_date = secondary.publication_date
            if not primary.series and secondary.series:
                primary.series = secondary.series
            if primary.series_index is None and secondary.series_index is not None:
                primary.series_index = secondary.series_index
            if not primary.edition and secondary.edition:
                primary.edition = secondary.edition
            if not primary.rights and secondary.rights:
                primary.rights = secondary.rights
            if not primary.source and secondary.source:
                primary.source = secondary.source
            # For description, prefer longer one if both exist
            if secondary.description:
                if not primary.description or len(secondary.description) > len(primary.description):
                    primary.description = secondary.description
            if primary.page_count is None and secondary.page_count:
                primary.page_count = secondary.page_count
            if primary.word_count is None and secondary.word_count:
                primary.word_count = secondary.word_count
            # Merge keywords arrays
            if secondary.keywords:
                if primary.keywords:
                    primary.keywords = list(set(primary.keywords + secondary.keywords))
                else:
                    primary.keywords = secondary.keywords
            if not primary.color and secondary.color:
                primary.color = secondary.color
            # Keep earliest created_at
            if secondary.created_at and (not primary.created_at or secondary.created_at < primary.created_at):
                primary.created_at = secondary.created_at

            # === Merge relationships (union) ===
            # Authors
            existing_author_ids = {a.id for a in primary.authors}
            for author in secondary.authors:
                if author.id not in existing_author_ids:
                    primary.authors.append(author)

            # Subjects
            existing_subject_ids = {s.id for s in primary.subjects}
            for subject in secondary.subjects:
                if subject.id not in existing_subject_ids:
                    primary.subjects.append(subject)

            # Tags
            existing_tag_ids = {t.id for t in primary.tags}
            for tag in secondary.tags:
                if tag.id not in existing_tag_ids:
                    primary.tags.append(tag)

            # Contributors - move to primary using SQL
            from .db.models import Contributor as ContributorModel
            for contrib in list(secondary.contributors):
                self.session.execute(
                    update(ContributorModel).where(ContributorModel.id == contrib.id).values(book_id=primary.id)
                )

            # Identifiers - move unique ones to primary using SQL
            from .db.models import Identifier as IdentifierModel
            existing_identifiers = {(i.scheme, i.value) for i in primary.identifiers}
            for ident in list(secondary.identifiers):
                if (ident.scheme, ident.value) not in existing_identifiers:
                    self.session.execute(
                        update(IdentifierModel).where(IdentifierModel.id == ident.id).values(book_id=primary.id)
                    )

            # Files - move to primary (handle duplicates by hash)
            # Must use SQL UPDATE to bypass cascade delete on the relationship
            from .db.models import File as FileModel

            for file in list(secondary.files):
                if file.file_hash in primary_hashes:
                    # Duplicate file - explicitly delete
                    if delete_secondary_files:
                        file_path = self.library_path / file.path
                        if file_path.exists():
                            file_path.unlink()
                            logger.debug(f"Deleted duplicate file: {file_path}")
                    self.session.execute(
                        update(FileModel).where(FileModel.id == file.id).values(book_id=None)
                    )
                    self.session.delete(file)
                else:
                    # Move file to primary using direct SQL to bypass cascade
                    self.session.execute(
                        update(FileModel).where(FileModel.id == file.id).values(book_id=primary.id)
                    )
                    primary_hashes.add(file.file_hash)

            # Covers - move to primary using SQL to bypass cascade
            from .db.models import Cover as CoverModel
            for cover in list(secondary.covers):
                self.session.execute(
                    update(CoverModel).where(CoverModel.id == cover.id).values(
                        book_id=primary.id,
                        is_primary=False
                    )
                )

            # Concepts - move to primary using SQL
            from .db.models import BookConcept
            for concept in list(secondary.concepts):
                self.session.execute(
                    update(BookConcept).where(BookConcept.id == concept.id).values(book_id=primary.id)
                )

            # Reading sessions - move to primary using SQL
            from .db.models import ReadingSession
            for sess in list(secondary.sessions):
                self.session.execute(
                    update(ReadingSession).where(ReadingSession.id == sess.id).values(book_id=primary.id)
                )

            # Marginalia - add primary to any marginalia that references secondary
            for entry in list(secondary.marginalia):
                if primary not in entry.books:
                    entry.books.append(primary)

            # Reviews and view overrides are authored data (book-A-B4).
            from .services.book_merge import move_reviews_and_view_overrides
            move_reviews_and_view_overrides(self.session, secondary.id, primary.id)

            # Expire secondary so ORM doesn't cascade delete moved items
            self.session.expire(secondary)
            self.session.flush()

            # Personal metadata - merge intelligently
            if secondary.personal:
                if primary.personal:
                    # Keep higher rating
                    if secondary.personal.rating and (
                        not primary.personal.rating or
                        secondary.personal.rating > primary.personal.rating
                    ):
                        primary.personal.rating = secondary.personal.rating
                    # Keep "read" status over "unread"
                    status_priority = {'read': 0, 'reading': 1, 'abandoned': 2, 'unread': 3}
                    if status_priority.get(secondary.personal.reading_status, 3) < status_priority.get(primary.personal.reading_status, 3):
                        primary.personal.reading_status = secondary.personal.reading_status
                    # Keep higher progress
                    if secondary.personal.reading_progress and (
                        not primary.personal.reading_progress or
                        secondary.personal.reading_progress > primary.personal.reading_progress
                    ):
                        primary.personal.reading_progress = secondary.personal.reading_progress
                    # Keep favorite if either is favorite
                    if secondary.personal.favorite:
                        primary.personal.favorite = True
                    # Keep earliest date_added
                    if secondary.personal.date_added and (
                        not primary.personal.date_added or
                        secondary.personal.date_added < primary.personal.date_added
                    ):
                        primary.personal.date_added = secondary.personal.date_added
                    # Keep dates if set
                    if secondary.personal.date_started and not primary.personal.date_started:
                        primary.personal.date_started = secondary.personal.date_started
                    if secondary.personal.date_finished and not primary.personal.date_finished:
                        primary.personal.date_finished = secondary.personal.date_finished
                    # Merge personal_tags
                    if secondary.personal.personal_tags:
                        if primary.personal.personal_tags:
                            primary.personal.personal_tags = list(set(
                                primary.personal.personal_tags + secondary.personal.personal_tags
                            ))
                        else:
                            primary.personal.personal_tags = secondary.personal.personal_tags
                else:
                    # Move secondary's personal metadata to primary
                    secondary.personal.book_id = primary.id

            # Delete secondary book
            deleted_ids.append(secondary.id)
            self.session.delete(secondary)

        # Update primary's timestamp
        primary.updated_at = utc_now()

        self.session.commit()
        logger.info(f"Merged {len(deleted_ids)} books into '{primary.title}' (ID: {primary.id})")

        return primary, deleted_ids

    def find_similar(
        self,
        book_id: int,
        top_k: int = 10,
        similarity_config: Optional[Any] = None,
        filter_language: bool = True,
    ) -> List[Tuple[Book, float]]:
        """
        Find books similar to the given book.

        Uses semantic similarity based on content, metadata, etc.

        Args:
            book_id: ID of the query book
            top_k: Number of similar books to return (default 10)
            similarity_config: Optional BookSimilarity instance
                             (default: balanced preset)
            filter_language: If True, only return books in same language

        Returns:
            List of (book, similarity_score) tuples, sorted by similarity

        Example:
            >>> similar = lib.find_similar(42, top_k=5)
            >>> for book, score in similar:
            ...     print(f"{book.title}: {score:.2f}")
        """
        from book_memex.similarity import BookSimilarity

        # Get query book
        query_book = self.get_book(book_id)
        if not query_book:
            logger.warning(f"Book {book_id} not found")
            return []

        # Get candidate books
        candidates_query = self.query()
        if filter_language and query_book.language:
            candidates_query = candidates_query.filter_by_language(query_book.language)

        candidates = candidates_query.all()

        if not candidates:
            return []

        # Configure similarity - auto-detect sparse data
        if similarity_config is None:
            # Check if query book has extracted text
            has_extracted_text = False
            for file in query_book.files:
                if file.extracted_text and file.extracted_text.content:
                    if len(file.extracted_text.content) > 500:  # Minimum useful text
                        has_extracted_text = True
                        break

            if has_extracted_text:
                similarity_config = BookSimilarity().balanced()
                logger.debug(f"Using balanced preset for book with extracted text")
            else:
                similarity_config = BookSimilarity().sparse_friendly()
                logger.debug(f"Using sparse_friendly preset for book without extracted text")

        # Fit on all candidates for performance
        similarity_config.fit(candidates)

        # Find similar books
        results = similarity_config.find_similar(query_book, candidates, top_k=top_k)

        logger.debug(
            f"Found {len(results)} similar books to '{query_book.title}'"
        )

        return results

    def compute_similarity_matrix(
        self,
        book_ids: Optional[List[int]] = None,
        similarity_config: Optional[Any] = None,
    ) -> Tuple[List[Book], Any]:
        """
        Compute pairwise similarity matrix for books.

        Args:
            book_ids: Optional list of book IDs (default: all books)
            similarity_config: Optional BookSimilarity instance
                             (default: balanced preset)

        Returns:
            Tuple of (books, similarity_matrix)
            where similarity_matrix[i][j] = similarity(books[i], books[j])

        Example:
            >>> books, matrix = lib.compute_similarity_matrix()
            >>> # matrix[0][1] is similarity between books[0] and books[1]
        """
        from book_memex.similarity import BookSimilarity

        # Get books
        if book_ids:
            books = [self.get_book(book_id) for book_id in book_ids]
            books = [b for b in books if b is not None]  # Filter None
        else:
            books = self.query().all()

        if not books:
            logger.warning("No books found for similarity matrix")
            return [], None

        # Configure similarity
        if similarity_config is None:
            similarity_config = BookSimilarity().balanced()

        # Fit and compute matrix
        similarity_config.fit(books)
        matrix = similarity_config.similarity_matrix(books)

        logger.debug(f"Computed {len(books)}x{len(books)} similarity matrix")

        return books, matrix


class QueryBuilder:
    """Fluent query builder for books."""

    def __init__(self, session: Session):
        self.session = session
        # Exclude soft-deleted books (workspace C1). The fluent builder is
        # the user-facing search surface; archived books are reached via the
        # explicit get_book(..., include_archived=True) path instead.
        self._query = session.query(Book).filter(Book.archived_at.is_(None))

    def filter_by_title(self, title: str, exact: bool = False) -> 'QueryBuilder':
        """Filter by title."""
        if exact:
            self._query = self._query.filter(Book.title == title)
        else:
            self._query = self._query.filter(Book.title.ilike(f"%{title}%"))
        return self

    def filter_by_author(self, author: str) -> 'QueryBuilder':
        """Filter by author name."""
        self._query = self._query.join(Book.authors).filter(
            Author.name.ilike(f"%{author}%")
        )
        return self

    def filter_by_subject(self, subject: str) -> 'QueryBuilder':
        """Filter by subject."""
        self._query = self._query.join(Book.subjects).filter(
            Subject.name.ilike(f"%{subject}%")
        )
        return self

    def filter_by_language(self, language: str) -> 'QueryBuilder':
        """Filter by language code."""
        self._query = self._query.filter(Book.language == language)
        return self

    def filter_by_publisher(self, publisher: str) -> 'QueryBuilder':
        """Filter by publisher."""
        self._query = self._query.filter(Book.publisher.ilike(f"%{publisher}%"))
        return self

    def filter_by_year(self, year: int) -> 'QueryBuilder':
        """Filter by publication year.

        Args:
            year: Publication year (e.g., 1975)

        Returns:
            Self for chaining
        """
        # publication_date can be "YYYY", "YYYY-MM", or "YYYY-MM-DD"
        # So we match if it starts with the year
        year_str = str(year)
        self._query = self._query.filter(Book.publication_date.like(f"{year_str}%"))
        return self

    def filter_by_text(self, search_text: str) -> 'QueryBuilder':
        """Filter by full-text search.

        Uses FTS5 to search across title, description, and extracted text.

        Args:
            search_text: Text to search for

        Returns:
            Self for chaining
        """
        from sqlalchemy import text as sql_text

        # Query FTS5 table for matching book IDs
        result = self.session.execute(
            sql_text("""
            SELECT book_id
            FROM books_fts
            WHERE books_fts MATCH :query
            ORDER BY rank
            """),
            {"query": search_text}
        )
        book_ids = [row[0] for row in result]

        if book_ids:
            self._query = self._query.filter(Book.id.in_(book_ids))
        else:
            # No matches - ensure query returns empty
            self._query = self._query.filter(Book.id == -1)

        return self

    def filter_by_reading_status(self, status: str) -> 'QueryBuilder':
        """Filter by reading status."""
        self._query = self._query.join(Book.personal).filter(
            PersonalMetadata.reading_status == status
        )
        return self

    def filter_by_rating(self, min_rating: int, max_rating: int = 5) -> 'QueryBuilder':
        """Filter by rating range."""
        self._query = self._query.join(Book.personal).filter(
            and_(
                PersonalMetadata.rating >= min_rating,
                PersonalMetadata.rating <= max_rating
            )
        )
        return self

    def filter_by_favorite(self, is_favorite: bool = True) -> 'QueryBuilder':
        """Filter by favorite status."""
        from sqlalchemy import or_
        if is_favorite:
            # Only books explicitly marked as favorite
            self._query = self._query.join(Book.personal).filter(
                PersonalMetadata.favorite == True
            )
        else:
            # Books not favorited (including those without PersonalMetadata)
            self._query = self._query.outerjoin(Book.personal).filter(
                or_(
                    PersonalMetadata.favorite == False,
                    PersonalMetadata.favorite.is_(None)
                )
            )
        return self

    def filter_by_format(self, format_name: str) -> 'QueryBuilder':
        """Filter by file format (e.g., 'pdf', 'epub')."""
        from .db.models import File
        self._query = self._query.join(Book.files).filter(
            File.format.ilike(f'%{format_name}%')
        )
        return self

    def order_by(self, field: str, desc: bool = False) -> 'QueryBuilder':
        """
        Order results.

        Args:
            field: Field name (title, created_at, publication_date)
            desc: Descending order if True
        """
        field_map = {
            'title': Book.title,
            'created_at': Book.created_at,
            'publication_date': Book.publication_date,
        }

        if field in field_map:
            order_field = field_map[field]
            if desc:
                order_field = order_field.desc()
            self._query = self._query.order_by(order_field)

        return self

    def limit(self, limit: int) -> 'QueryBuilder':
        """Limit number of results."""
        self._query = self._query.limit(limit)
        return self

    def offset(self, offset: int) -> 'QueryBuilder':
        """Set result offset."""
        self._query = self._query.offset(offset)
        return self

    def all(self) -> List[Book]:
        """Execute query and return all results."""
        return self._query.all()

    def first(self) -> Optional[Book]:
        """Execute query and return first result."""
        return self._query.first()

    def count(self) -> int:
        """Get count of matching books."""
        return self._query.count()
