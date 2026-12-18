"""
Services for book-memex business logic.

Provides a unified service layer for all book-memex operations.

The service classes are resolved on first attribute access, so importing one
light service module (``services.tombstones``, ``services.content_search``)
does not load the import and extraction stack (PyMuPDF, pypdf, ebooklib,
Pillow) with it (audit book-A-P2).
"""

import importlib as _importlib

_LAZY = {
    # Core services
    'TextExtractionService': '.text_extraction',
    'ImportService': '.import_service',
    'ExportService': '.export_service',

    # Personal/user services
    'ReadingQueueService': '.queue_service',
    'PersonalMetadataService': '.personal_metadata_service',
    'MarginaliaService': '.marginalia_service',

    # Library organization
    'ViewService': '.view_service',
}

__all__ = list(_LAZY)


def __getattr__(name):
    if name not in _LAZY:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(_importlib.import_module(_LAZY[name], __name__), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(_LAZY))
