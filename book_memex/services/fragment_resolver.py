"""Resolve a book URI fragment to bounded segment text (audit book-A-B17).

``get_record("book-memex://book/<id>#<fragment>")`` returns the book and,
when the fragment names a position this archive indexes, a ``segment``: the
position it resolved and a bounded excerpt of the text there (memex
contract C15). Three fragment forms resolve:

- ``page=<n>``: the PDF page ``n`` (1-based), exactly.
- ``epubcfi(/6/<2k>[<idref>]!...)``: the EPUB chapter at spine step ``2k``
  (or with item id ``idref``). The stored text is per chapter, so a CFI that
  points inside a chapter resolves to the chapter start
  (``"precision": "chapter"``).
- ``offset=<o>[,length=<n>]``: a byte range in a TXT or MD file, the form
  content search emits for text segments. Offsets count UTF-8 bytes of the
  stored text, which equal the file's bytes when the file is valid UTF-8.

``cfi-range=`` and ``text-match=`` are echoed by ``get_record`` but not
resolved. A fragment that does not resolve returns no segment and a short
``note`` saying why; the parent record still comes back.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from ..db.models import Book, BookContent, File

#: Characters of segment text returned with a resolved fragment.
SEGMENT_EXCERPT_CHARS = 4000

_PAGE = re.compile(r"^page=(\d+)$")
_OFFSET = re.compile(r"^offset=(\d+)(?:,length=(\d+))?$")
_CFI_SPINE = re.compile(r"^epubcfi\(\s*/6/(\d+)(?:\[([^\]]*)\])?")

NOT_INDEXED = (
    "the book's text is not indexed; `book-memex reindex-content --book <id>` "
    "builds the index"
)


def _segments(session: Session, book: Book, segment_type: str):
    """Segments of one type for *book*, live rows first, by file then index."""
    return (
        session.query(BookContent, File.format)
        .join(File, File.id == BookContent.file_id)
        .filter(File.book_id == book.id, BookContent.segment_type == segment_type)
        .order_by(
            BookContent.archived_at.isnot(None),
            File.archived_at.isnot(None),
            File.id,
            BookContent.segment_index,
        )
    )


def _excerpt(text: str, max_chars: int) -> Tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars], True


def _shape(
    row: BookContent, fmt: str, text: str, *, max_chars: int, precision: str,
    extra: Dict[str, Any],
) -> Dict[str, Any]:
    excerpt, truncated = _excerpt(text, max_chars)
    seg: Dict[str, Any] = {"type": row.segment_type}
    seg.update(extra)
    seg.update({
        "precision": precision,
        "segment_index": row.segment_index,
        "content_id": row.id,
        "format": fmt,
        "title": row.title,
        "extraction_status": row.extraction_status,
        "text": excerpt,
        "text_length": len(text),
        "truncated": truncated,
    })
    return seg


def _book_has_index(session: Session, book: Book) -> bool:
    return (
        session.query(BookContent.id)
        .join(File, File.id == BookContent.file_id)
        .filter(File.book_id == book.id)
        .first()
        is not None
    )


def _resolve_page(session, book, page: int, max_chars: int):
    if page < 1:
        return None, "page numbers start at 1"
    hit = (
        _segments(session, book, "page")
        .filter(BookContent.start_page <= page, BookContent.end_page >= page)
        .first()
    )
    if hit is None:
        return None, (f"no page {page} in the indexed text" if _book_has_index(session, book)
                      else NOT_INDEXED)
    row, fmt = hit
    seg = _shape(row, fmt, row.content or "", max_chars=max_chars,
                 precision="exact", extra={"page": page})
    if row.extraction_status == "no_text_layer":
        seg["note"] = "this page has no text layer (a scan without OCR)"
    return seg, None


def _cfi_spine(cfi: str) -> Tuple[Optional[int], Optional[str]]:
    m = _CFI_SPINE.match(cfi or "")
    if not m:
        return None, None
    return int(m.group(1)), (m.group(2) or None)


def _resolve_cfi(session, book, fragment: str, max_chars: int):
    step, idref = _cfi_spine(fragment)
    if step is None:
        return None, "unrecognized epubcfi: expected epubcfi(/6/<n>[<idref>]!...)"
    chapters: List[Tuple[BookContent, str]] = _segments(session, book, "chapter").all()
    if not chapters:
        return None, NOT_INDEXED if not _book_has_index(session, book) else (
            "the book has no indexed EPUB chapters")
    by_step = by_idref = None
    for row, fmt in chapters:
        anchor = row.anchor if isinstance(row.anchor, dict) else {}
        s, i = _cfi_spine(anchor.get("cfi", ""))
        if by_step is None and s == step and (idref is None or i is None or i == idref):
            by_step = (row, fmt)
        if by_idref is None and idref is not None and i == idref:
            by_idref = (row, fmt)
    hit = by_step or by_idref
    if hit is None:
        return None, f"no EPUB chapter at spine step {step}"
    row, fmt = hit
    cfi = (row.anchor or {}).get("cfi") if isinstance(row.anchor, dict) else None
    exact = cfi is not None and fragment == cfi
    return _shape(row, fmt, row.content or "", max_chars=max_chars,
                  precision="exact" if exact else "chapter",
                  extra={"cfi": cfi}), None


def _resolve_offset(session, book, offset: int, length: Optional[int], max_chars: int):
    rows: List[Tuple[BookContent, str]] = _segments(session, book, "text").all()
    if not rows:
        return None, NOT_INDEXED if not _book_has_index(session, book) else (
            "the book has no indexed plain-text file")
    for row, fmt in rows:
        anchor = row.anchor if isinstance(row.anchor, dict) else {}
        start = int(anchor.get("offset", 0) or 0)
        data = (row.content or "").encode("utf-8")
        size = int(anchor.get("length", len(data)) or len(data))
        if not (start <= offset < start + max(size, 1)):
            continue
        rel = offset - start
        end = len(data) if length is None else min(len(data), rel + length)
        piece = data[rel:end].decode("utf-8", "replace")
        extra = {"offset": offset}
        if length is not None:
            extra["length"] = length
        return _shape(row, fmt, piece, max_chars=max_chars, precision="exact",
                      extra=extra), None
    return None, f"offset {offset} is past the end of the indexed text"


def resolve_fragment(
    session: Session, book: Book, fragment: str, *,
    max_chars: int = SEGMENT_EXCERPT_CHARS,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """``(segment, None)`` when *fragment* resolves, else ``(None, note)``.

    Archived segments and files are used only when nothing live matches
    (the record itself may be archived; ``get_record`` still resolves it).
    """
    frag = (fragment or "").strip()
    m = _PAGE.match(frag)
    if m:
        return _resolve_page(session, book, int(m.group(1)), max_chars)
    if frag.startswith("epubcfi("):
        return _resolve_cfi(session, book, frag, max_chars)
    m = _OFFSET.match(frag)
    if m:
        length = int(m.group(2)) if m.group(2) is not None else None
        return _resolve_offset(session, book, int(m.group(1)), length, max_chars)
    return None, (
        "fragment echoed, not resolved: get_record resolves page=<n>, "
        "epubcfi(...) and offset=<o>[,length=<n>]"
    )
