"""PDF content extractor.

One Segment per page. Anchor is {"page": <1-based>}. Pages with empty or
near-empty text (< 5 non-whitespace chars) are flagged
extraction_status="no_text_layer" so downstream consumers can surface
the fact instead of silently indexing nothing.
"""

from pathlib import Path
from typing import Iterator

from . import Segment


_MIN_PAGE_TEXT_CHARS = 5


def _page_segment(index: int, raw_text: str) -> Segment:
    stripped = (raw_text or "").strip()
    status = "ok" if len(stripped) >= _MIN_PAGE_TEXT_CHARS else "no_text_layer"
    return Segment(
        segment_type="page",
        segment_index=index,
        title=None,
        anchor={"page": index + 1},  # 1-based
        text=stripped if status == "ok" else "",
        start_page=index + 1,
        end_page=index + 1,
        extraction_status=status,
    )


def _extract_with_pymupdf(file_path: Path) -> Iterator[Segment]:
    import fitz

    # Suppress MuPDF C-level stderr chatter on malformed PDFs so CLI JSON output stays clean.
    fitz.TOOLS.mupdf_display_errors(False)
    doc = fitz.open(str(file_path))
    try:
        for i in range(len(doc)):
            try:
                text = doc[i].get_text("text") or ""
            except Exception:
                text = ""
            yield _page_segment(i, text)
    finally:
        doc.close()


def _extract_with_pypdf(file_path: Path) -> Iterator[Segment]:
    from pypdf import PdfReader

    reader = PdfReader(str(file_path))
    for i, page in enumerate(reader.pages):
        try:
            text = page.extract_text() or ""
        except Exception:
            text = ""
        yield _page_segment(i, text)


class PdfExtractor:
    version = "pdf-v1"

    def supports(self, book_format: str) -> bool:
        return book_format.lower() == "pdf"

    def extract(self, file_path: Path) -> Iterator[Segment]:
        try:
            import fitz  # noqa: F401
        except ImportError:
            yield from _extract_with_pypdf(file_path)
            return

        try:
            yield from _extract_with_pymupdf(file_path)
        except Exception:
            yield from _extract_with_pypdf(file_path)
