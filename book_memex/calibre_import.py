"""
Calibre library import functionality.

Provides functions to import books from a Calibre library into a book-memex library.
"""

from pathlib import Path
from typing import Optional, Dict, Any
import logging

logger = logging.getLogger(__name__)

#: Where each import outcome (``ImportOutcome`` value) is counted in a bulk
#: import's results; shared with the REST folder and OPDS imports.
OUTCOME_TALLY = {
    "imported": "imported",
    "added_format": "imported",
    "duplicate": "duplicates",
    "archived_duplicate": "archived",
}


def import_calibre_library(
    calibre_path: Path,
    library,
    limit: Optional[int] = None
) -> Dict[str, Any]:
    """
    Import books from a Calibre library.

    Args:
        calibre_path: Path to the Calibre library folder
        library: An open book-memex Library instance
        limit: Maximum number of books to import

    Returns:
        Dictionary with import results, counted by what each entry's import
        did (``Library.last_import_outcome``), like a folder import:
        - total: Number of books found
        - imported: New books, or a new format added to an existing book
        - duplicates: Every file was already in the library
        - archived: The files belong to a soft-deleted book (it stays archived)
        - failed: Number of books that failed to import
        - errors: List of error messages
    """
    results = {
        "total": 0,
        "imported": 0,
        "duplicates": 0,
        "archived": 0,
        "failed": 0,
        "errors": []
    }

    # Find all metadata.opf files
    opf_files = list(calibre_path.rglob("metadata.opf"))

    if limit:
        opf_files = opf_files[:limit]

    results["total"] = len(opf_files)

    if len(opf_files) == 0:
        results["errors"].append("No books found. Make sure this is a Calibre library directory.")
        return results

    for opf_path in opf_files:
        try:
            book = library.add_calibre_book(opf_path)
            if book:
                outcome = getattr(library, "last_import_outcome", None)
                results[OUTCOME_TALLY.get(getattr(outcome, "value", outcome), "imported")] += 1
            else:
                results["failed"] += 1
                results["errors"].append(f"Failed to import: {opf_path.parent.name}")
        except Exception as e:
            results["failed"] += 1
            results["errors"].append(f"{opf_path.parent.name}: {str(e)}")
            logger.debug(f"Failed to import {opf_path.parent.name}: {e}")

    return results
